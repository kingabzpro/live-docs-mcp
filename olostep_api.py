"""Discover public docs and retrieve Markdown through Olostep."""

import asyncio
import os
from urllib.parse import urlsplit

import httpx


PAGE_LIMIT = 4


class OlostepError(RuntimeError):
    """The API or requested page did not return usable data."""


class Olostep:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.slots = asyncio.Semaphore(PAGE_LIMIT)

    @staticmethod
    def connect() -> httpx.AsyncClient:
        key = os.environ.get("OLOSTEP_API_KEY", "").strip()
        if not key:
            raise RuntimeError("Set OLOSTEP_API_KEY in the environment before running the server.")
        return httpx.AsyncClient(
            base_url="https://api.olostep.com/v1/",
            headers={"Authorization": f"Bearer {key}"},
            timeout=35,
        )

    async def _post(self, endpoint: str, **payload):
        try:
            response = await self.http.post(endpoint, json=payload)
            response.raise_for_status()
            result = response.json()["result"]
            if not isinstance(result, dict):
                raise ValueError("Missing result object")
            return result
        except httpx.HTTPStatusError as exc:
            raise OlostepError(f"Olostep {endpoint} returned HTTP {exc.response.status_code}.") from None
        except (httpx.RequestError, KeyError, TypeError, ValueError):
            raise OlostepError(f"Olostep {endpoint} failed or returned invalid data.") from None

    async def discover(self, library: str, topic: str, domain: str) -> dict[str, str]:
        result = await self._post(
            "searches",
            query=f"{library} official documentation {topic}",
            include_domains=[domain],
            limit=PAGE_LIMIT,
        )
        links = result.get("links")
        if not isinstance(links, list):
            raise OlostepError("Olostep searches returned no valid links list.")
        sources = {}
        for link in links:
            try:
                url = urlsplit(link["url"])
                if (url.scheme != "https" or url.hostname != domain
                        or url.username is not None or url.port not in (None, 443)):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            title = link.get("title")
            sources.setdefault(url._replace(fragment="", netloc=domain).geturl(),
                               title[:200] if isinstance(title, str) and title.strip() else domain)
            if len(sources) == PAGE_LIMIT:
                break
        return sources

    async def scrape(self, url: str) -> str:
        async with self.slots:
            data = await self._post("scrapes", url_to_scrape=url, formats=["markdown"], max_age=0)
        markdown = data.get("markdown_content")
        metadata = data.get("page_metadata")
        status = metadata.get("status_code") if isinstance(metadata, dict) else None
        if not isinstance(markdown, str) or not markdown.strip() or isinstance(status, int) and status >= 400:
            raise OlostepError("The source returned no usable Markdown.")
        return markdown
