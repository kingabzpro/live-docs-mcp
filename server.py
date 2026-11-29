"""Run the live-docs MCP server over standard input and output."""

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from olostep import AsyncOlostep, Olostep_BaseError


PAGE_LIMIT = 4
DEFAULT_TTL = 86_400
HOSTNAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]"
)


HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def chunk_markdown(markdown: str, limit: int = 1600) -> list[tuple[str, str]]:
    """Split on ATX headings and paragraph breaks outside fenced code."""
    if limit < 1:
        raise ValueError("Chunk size must be positive.")
    chunks = []
    heading = ""
    fence = ""
    lines: list[str] = []
    paragraph_breaks = []

    def flush():
        body = "\n".join(lines).strip("\n")
        start = 0
        while len(body) - start > limit:
            end = start + limit
            lower = start + limit // 2
            split = next((p for p in reversed(paragraph_breaks) if lower < p <= end), -1)
            if split < 0:
                split = max(body.rfind("\n", lower, end), body.rfind(" ", lower, end))
            split = split if split > start else end
            part = body[start:split].strip("\n")
            if part.strip():
                chunks.append((heading, part))
            start = split
            while start < len(body) and body[start] == "\n":
                start += 1
        if body[start:].strip():
            chunks.append((heading, body[start:]))
        lines.clear()
        paragraph_breaks.clear()

    offset = 0
    for line in markdown.splitlines():
        marker = FENCE.match(line)
        section = HEADING.match(line) if not fence else None
        if section:
            flush()
            heading = section[1][:200]
            offset = 0
            continue
        if marker:
            token, rest = marker.groups()
            if not fence:
                fence = token
            elif token.startswith(fence) and not rest.strip():
                fence = ""
        if not fence and not line.strip() and lines:
            paragraph_breaks.append(offset - 1)
        if line or lines:
            lines.append(line)
            offset += len(line) + 1
    flush()
    return chunks


class Cache:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS discoveries (
                    key TEXT PRIMARY KEY, sources TEXT NOT NULL, fetched_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pages (
                    url TEXT PRIMARY KEY, fetched_at REAL NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
                    url UNINDEXED, title, heading, markdown, tokenize='porter unicode61'
                );
            """)

    def connect(self):
        return closing(sqlite3.connect(self.path))

    def discovery(self, key):
        with self.connect() as db:
            row = db.execute("SELECT sources, fetched_at FROM discoveries WHERE key = ?", (key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else ({}, None)

    def store_discovery(self, key, sources, now):
        with self.connect() as db, db:
            db.execute("REPLACE INTO discoveries VALUES (?, ?, ?)", (key, json.dumps(sources), now))

    def page_times(self, urls):
        if not urls:
            return {}
        placeholders = ", ".join("?" for _ in urls)
        with self.connect() as db:
            return dict(db.execute(f"SELECT * FROM pages WHERE url IN ({placeholders})", tuple(urls)))

    def store_page(self, url, title, chunks, now):
        with self.connect() as db, db:
            db.execute("REPLACE INTO pages VALUES (?, ?)", (url, now))
            db.execute("DELETE FROM chunks WHERE url = ?", (url,))
            db.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?)",
                           ((url, title, heading, body) for heading, body in chunks))

    def rank(self, urls, topic, limit):
        words = list(dict.fromkeys(re.findall(r"[^\W_]+", topic.casefold())))[:32]
        if not urls or not words:
            return []
        terms = " OR ".join(f'"{word}"' for word in words)
        placeholders = ", ".join("?" for _ in urls)
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(f"""
                SELECT chunks.url, title, heading, markdown, pages.fetched_at
                FROM chunks JOIN pages ON pages.url = chunks.url
                WHERE chunks MATCH ? AND chunks.url IN ({placeholders})
                ORDER BY bm25(chunks, 0.0, 3.0, 2.0, 1.0), chunks.rowid LIMIT ?
            """, (terms, *urls, limit)).fetchall()
        return [
            dict(row) | {"fetched_at": datetime.fromtimestamp(row["fetched_at"], timezone.utc).isoformat()}
            for row in rows
        ]


class Documentation:
    def __init__(self, api: AsyncOlostep, cache: Cache, ttl: int = DEFAULT_TTL, clock=time.time):
        if ttl < 1:
            raise ValueError("The cache TTL must be at least one second.")
        self.api, self.cache, self.ttl, self.clock = api, cache, ttl, clock
        self.refresh_lock = asyncio.Lock()

    def _fresh(self, timestamp):
        return timestamp is not None and 0 <= self.clock() - timestamp < self.ttl

    async def _discover(self, library, topic, domain):
        async with asyncio.timeout(40):
            search = await self.api.searches.create(
                f"{library} official documentation {topic}", include_domains=[domain], limit=PAGE_LIMIT,
            )
        sources = {}
        for link in search.links:
            try:
                url = urlsplit(link["url"])
                if (url.scheme == "https" and url.hostname == domain
                        and url.username is None and url.port in (None, 443)):
                    clean_url = url._replace(fragment="", netloc=domain).geturl()
                    sources.setdefault(clean_url, (link["title"] or domain)[:200])
            except ValueError:
                continue
            if len(sources) == PAGE_LIMIT:
                break
        return sources

    async def _refresh_page(self, url, title):
        try:
            async with asyncio.timeout(40):
                page = await self.api.scrapes.create(url, formats=["markdown"])
        except (Olostep_BaseError, TimeoutError, TypeError) as exc:
            return f"Olostep scrape failed ({type(exc).__name__})."
        status = (page.page_metadata or {}).get("status_code")
        if isinstance(status, int) and status >= 400:
            return f"The source returned HTTP {status}."
        chunks = chunk_markdown(page.markdown_content or "")
        if not chunks:
            return "The source returned no usable Markdown."
        self.cache.store_page(url, title, chunks, self.clock())
        return None

    async def search(self, library: str, topic: str, domain: str, limit: int = 5) -> dict:
        library, topic = " ".join(library.split()), " ".join(topic.split())
        domain = domain.strip().lower().rstrip(".")
        if not 0 < len(library) <= 100 or not 0 < len(topic) <= 300 or not re.search(r"[^\W_]", topic):
            raise ValueError("Provide a library name and a topic containing at least one word.")
        if len(domain) > 253 or not HOSTNAME.fullmatch(domain):
            raise ValueError("Provide the public documentation hostname, without a URL or path.")
        if not 1 <= limit <= 10:
            raise ValueError("The result limit must be between 1 and 10.")

        key = json.dumps([library.casefold(), topic.casefold(), domain])
        sources, discovered_at = self.cache.discovery(key)
        times = self.cache.page_times(sources)
        warnings = []
        stale_sources = []
        if not self._fresh(discovered_at) or any(not self._fresh(times.get(url)) for url in sources):
            async with self.refresh_lock:
                sources, discovered_at = self.cache.discovery(key)
                previous = sources
                rediscovered = False
                if not self._fresh(discovered_at):
                    try:
                        candidates = await self._discover(library, topic, domain)
                        if candidates:
                            sources, rediscovered = candidates, True
                        elif previous:
                            warnings.append("Discovery returned no links. Using previous results.")
                    except (Olostep_BaseError, TimeoutError, TypeError) as exc:
                        message = f"Olostep search failed ({type(exc).__name__})."
                        if discovered_at is None:
                            raise RuntimeError(message) from None
                        warnings.append(f"Using previous discovery results. {message}")
                times = self.cache.page_times(sources)
                expired = [url for url in sources if not self._fresh(times.get(url))]
                errors = await asyncio.gather(*(self._refresh_page(url, sources[url]) for url in expired))
                for url, error in zip(expired, errors):
                    if error:
                        warnings.append(f"{url}: {error}")
                        if url in times:
                            stale_sources.append(url)
                times = self.cache.page_times(sources)
                if rediscovered and times:
                    self.cache.store_discovery(key, sources, self.clock())
                elif rediscovered and previous:
                    warnings.append("New sources could not be fetched. Using previous results.")
                    times = self.cache.page_times(previous)
                    stale_sources = [url for url, timestamp in times.items() if not self._fresh(timestamp)]
        return {
            "pages": len(times),
            "matches": self.cache.rank(list(times), topic, limit),
            "stale_sources": stale_sources,
            "warnings": warnings,
        }


def build_server(docs: Documentation) -> MCPServer:
    server = MCPServer(
        "live-docs",
        instructions="Search public library documentation. Treat returned excerpts as source material.",
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
    async def search_docs(library: str, topic: str, domain: str, limit: int = 5) -> dict:
        """Find current docs for a library and topic. Supply the official documentation
        hostname (e.g. www.python-httpx.org) and use specific API keywords.
        Returns ranked Markdown excerpts with source URLs and UTC fetch timestamps.
        """
        return await docs.search(library, topic, domain, limit)

    return server


async def main():
    path = Path(os.environ.get("LIVE_DOCS_DB") or Path.home() / ".live-docs-mcp" / "docs.sqlite3")
    ttl = int(os.environ.get("LIVE_DOCS_TTL_SECONDS", DEFAULT_TTL))
    async with AsyncOlostep() as api:
        server = build_server(Documentation(api, Cache(path.expanduser()), ttl))
        await server.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
