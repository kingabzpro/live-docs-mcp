import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from urllib.parse import urlsplit

from olostep import AsyncOlostep, RetryStrategy
from olostep.backend.transport_protocol import RawAPIResponse
from server import Cache, Documentation, chunk_markdown


class MarkdownTests(unittest.TestCase):
    def test_fenced_headings_and_long_sections(self):
        markdown = "# Guide\nintro\n```python\n# code comment\nprint(1)\n```\n## Setup\n" + "word " * 80
        chunks = chunk_markdown(markdown, limit=80)
        self.assertIn(("Guide", "intro\n```python\n# code comment\nprint(1)\n```"), chunks)
        self.assertTrue(all(len(body) <= 80 for _, body in chunks))
        self.assertEqual(sum(body.count("word") for heading, body in chunks if heading == "Setup"), 80)


class RetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "docs.sqlite3"
        self.now = 1000
        self.calls = []
        self.active = self.peak = 0
        self.changed = self.fail_scrape = self.page_not_found = False
        self.no_links = False
        self.malformed = ""
        self.api = await self.enterAsyncContext(AsyncOlostep(
            api_key="offline-test", _transport=self, retry_strategy=RetryStrategy(max_retries=1),
        ))
        self.cache = Cache(self.path)
        self.docs = Documentation(self.api, self.cache, ttl=10, clock=lambda: self.now)
        self.args = ("Example", "timeouts", "docs.example.com")

    async def close(self):
        pass

    async def request(self, request):
        data = request.json
        path = urlsplit(request.url).path
        self.calls.append(path)
        if path == self.malformed:
            return RawAPIResponse(200, {}, "[]")
        if path.endswith("searches"):
            self.assertEqual(data["include_domains"], ["docs.example.com"])
            links = [] if self.no_links else [
                {"url": "https://docs.example.com/timeouts#details", "title": "Timeouts"},
                {"url": "https://docs.example.com/overview", "title": "Overview"},
                {"url": "https://docs.example.com.evil.example/timeouts", "title": "Spoof"},
                {"url": "https://docs.example.com/timeouts", "title": "Duplicate"},
            ]
            return RawAPIResponse(200, {}, json.dumps({
                "id": "search_test", "created": 1000, "query": data["query"], "result": {"links": links},
            }))
        self.assertEqual(data["formats"], ["markdown"])
        url = data["url_to_scrape"]
        self.assertIn(url, {"https://docs.example.com/timeouts", "https://docs.example.com/overview"})
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        if self.fail_scrape and url.endswith("timeouts"):
            return RawAPIResponse(503, {}, "{}")
        body = "# Timeouts\nSet timeouts using " + ("new_setting." if self.changed else "old_setting.")
        if url.endswith("overview"):
            body = "# Overview\nA general overview mentioning timeouts."
        status = 404 if self.page_not_found and url.endswith("timeouts") else 200
        return RawAPIResponse(200, {}, json.dumps({
            "id": "scrape_test", "created": 1000, "url": url,
            "result": {"markdown_content": body, "page_metadata": {"status_code": status}},
        }))

    async def test_cold_discovery_filters_urls_and_scrapes_concurrently(self):
        result = await self.docs.search(*self.args)
        self.assertEqual(self.calls, ["/v1/searches", "/v1/scrapes", "/v1/scrapes"])
        self.assertEqual(self.peak, 2)
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["matches"][0]["url"], "https://docs.example.com/timeouts")

    async def test_warm_lookup_survives_reopening_the_database(self):
        first = await self.docs.search(*self.args)
        self.calls.clear()
        reopened = Documentation(self.api, Cache(self.path), ttl=10, clock=lambda: self.now)
        second = await reopened.search(*self.args)
        self.assertEqual(second, first)
        self.assertEqual(self.calls, [])

    async def test_expired_page_is_replaced_and_old_chunks_are_removed(self):
        await self.docs.search(*self.args)
        self.now += 10
        self.changed = True
        result = await self.docs.search(*self.args)
        self.assertIn("new_setting", result["matches"][0]["markdown"])
        self.assertEqual(self.cache.rank(["https://docs.example.com/timeouts"], "old", 5), [])

    async def test_failed_refresh_returns_stale_page_and_retries_next_call(self):
        await self.docs.search(*self.args)
        self.now += 10
        self.fail_scrape = True
        result = await self.docs.search(*self.args)
        self.assertEqual(result["stale_sources"], ["https://docs.example.com/timeouts"])
        self.assertIn("old_setting", result["matches"][0]["markdown"])
        self.fail_scrape, self.changed = False, True
        result = await self.docs.search(*self.args)
        self.assertEqual(result["stale_sources"], [])
        self.assertIn("new_setting", result["matches"][0]["markdown"])

    async def test_simultaneous_identical_requests_share_successful_fills(self):
        first, second = await asyncio.gather(self.docs.search(*self.args), self.docs.search(*self.args))
        self.assertEqual(first, second)
        self.assertEqual(len(self.calls), 3)

    async def test_empty_discovery_refresh_keeps_prior_results_and_retries(self):
        await self.docs.search(*self.args)
        self.now += 10
        self.no_links = True
        result = await self.docs.search(*self.args)
        self.assertEqual(result["pages"], 2)
        self.assertTrue(result["warnings"])
        self.no_links = False
        result = await self.docs.search(*self.args)
        self.assertEqual(result["warnings"], [])

    async def test_fts_operators_are_treated_as_literal_words(self):
        await self.docs.search(*self.args)
        result = self.cache.rank(["https://docs.example.com/overview"], '"timeout"* OR timeouts )', 2)
        self.assertEqual([item["heading"] for item in result], ["Overview"])

    async def test_target_http_error_is_not_indexed(self):
        self.page_not_found = True
        result = await self.docs.search(*self.args)
        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["matches"][0]["heading"], "Overview")
        self.assertTrue(result["warnings"])

    async def test_new_topic_reuses_fresh_pages_from_prior_discovery(self):
        await self.docs.search(*self.args)
        self.calls.clear()
        await self.docs.search("Example", "general overview", "docs.example.com")
        self.assertEqual(self.calls, ["/v1/searches"])

    async def test_malformed_search_response_keeps_previous_discovery(self):
        await self.docs.search(*self.args)
        self.now += 10
        self.malformed = "/v1/searches"
        result = await self.docs.search(*self.args)
        self.assertEqual(result["pages"], 2)
        self.assertIn("Using previous discovery", result["warnings"][0])

    async def test_malformed_scrape_response_keeps_previous_pages(self):
        await self.docs.search(*self.args)
        self.now += 10
        self.malformed = "/v1/scrapes"
        result = await self.docs.search(*self.args)
        self.assertEqual(result["pages"], 2)
        self.assertEqual(len(result["stale_sources"]), 2)

    async def test_stdio_subprocess_returns_ranked_excerpts_from_persistent_cache(self):
        from mcp import Client, StdioServerParameters

        self.now = time.time()
        expected = await self.docs.search(*self.args, limit=2)
        root = Path(__file__).resolve().parents[1]
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(root / "server.py")],
            cwd=root,
            env={"OLOSTEP_API_KEY": "offline-test", "LIVE_DOCS_DB": str(self.path)},
        )
        async with Client(params, read_timeout_seconds=15) as client:
            self.assertEqual([tool.name for tool in (await client.list_tools()).tools], ["search_docs"])
            result = await client.call_tool("search_docs", dict(zip(
                ("library", "topic", "domain", "limit"), (*self.args, 2)
            )))
        self.assertFalse(result.is_error)
        self.assertEqual(json.loads(result.content[0].text), expected)


if __name__ == "__main__":
    unittest.main()
