"""Benchmark live HTTPX documentation lookups with an empty and warm cache."""

import asyncio
from importlib.metadata import version
from pathlib import Path
import platform
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from doc_index import Cache
from olostep_api import Olostep
from server import Documentation


async def main():
    print(f"{platform.system()} | Python {platform.python_version()} | "
          f"MCP {version('mcp')} | SQLite {sqlite3.sqlite_version}")
    query = ("HTTPX", "timeouts", "www.python-httpx.org")
    cold_ms, warm_ms = [], []
    with TemporaryDirectory() as directory:
        for trial in range(1, 6):
            requests = []

            async def count_request(request):
                requests.append(request.url.path)

            async with Olostep.connect() as http:
                http.event_hooks["request"].append(count_request)
                docs = Documentation(Olostep(http), Cache(Path(directory) / f"trial-{trial}.sqlite3"))
                start = perf_counter()
                cold = await docs.search(*query)
                elapsed_ms = (perf_counter() - start) * 1000
                cold_requests = len(requests)
                if not cold["matches"] or cold["warnings"]:
                    print(f"Trial {trial} excluded ({elapsed_ms:.2f} ms, {cold_requests} requests): "
                          f"{'; '.join(cold['warnings']) or 'no matching excerpts'}")
                    continue

                trial_warm = []
                for _ in range(10):
                    start = perf_counter()
                    warm = await docs.search(*query)
                    trial_warm.append((perf_counter() - start) * 1000)
                    if warm != cold or len(requests) != cold_requests:
                        raise RuntimeError(f"Trial {trial} did not establish a stable warm cache.")
                cold_ms.append(elapsed_ms)
                warm_ms.extend(trial_warm)
            print(f"Trial {trial}: {cold['pages']} pages, {cold_requests} cold HTTP requests, "
                  f"cold {cold_ms[-1]:.2f} ms, warm median {median(trial_warm):.2f} ms")
            print(f"  Top source: {cold['matches'][0]['url']}")
            if len(cold_ms) == 3:
                break

    if not cold_ms:
        raise RuntimeError("No complete live trials. Check the Olostep responses above.")
    print(f"Cold median ({len(cold_ms)} runs): {median(cold_ms):.2f} ms")
    print(f"Warm median ({len(warm_ms)} runs): {median(warm_ms):.2f} ms")
    print(f"Median ratio: {median(cold_ms) / median(warm_ms):,.0f}x")
    print("Warm Olostep requests: 0")


if __name__ == "__main__":
    asyncio.run(main())
