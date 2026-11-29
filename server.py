"""Run the live-docs MCP server over standard input and output."""

import asyncio
import json
import os
from pathlib import Path
import re
import time

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from chunking import chunk_markdown
from doc_index import Cache
from olostep_api import Olostep, OlostepError


DEFAULT_TTL = 86_400
HOSTNAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]"
)


class Documentation:
    def __init__(self, api: Olostep, cache: Cache, ttl: int = DEFAULT_TTL, clock=time.time):
        if ttl < 1:
            raise ValueError("The cache TTL must be at least one second.")
        self.api, self.cache, self.ttl, self.clock = api, cache, ttl, clock
        self.refresh_lock = asyncio.Lock()

    def _fresh(self, timestamp):
        return timestamp is not None and 0 <= self.clock() - timestamp < self.ttl

    async def _refresh_page(self, url, title):
        try:
            chunks = chunk_markdown(await self.api.scrape(url))
            if chunks:
                self.cache.store_page(url, title, chunks, self.clock())
                return None
            return "The source returned no indexable Markdown."
        except OlostepError as exc:
            return str(exc)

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
                        candidates = await self.api.discover(library, topic, domain)
                        if candidates:
                            sources, rediscovered = candidates, True
                        elif previous:
                            warnings.append("Discovery returned no links. Using previous results.")
                    except OlostepError as exc:
                        if discovered_at is None:
                            raise
                        warnings.append(f"Using previous discovery results. {exc}")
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
    async with Olostep.connect() as http:
        server = build_server(Documentation(Olostep(http), Cache(path.expanduser()), ttl))
        await server.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
