# live-docs-mcp

A small Context7-inspired MCP server for searching public library documentation. Give it a library, a topic, and the official docs hostname. It returns ranked Markdown excerpts with source links and fetch timestamps.

`server.py` uses the official MCP Python SDK v2, HTTPX for Olostep requests, and Python's built-in SQLite module with FTS5.

## Get started

Use Python 3.11 or newer with SQLite FTS5 and an Olostep API key. The project was tested with Python 3.13. [Olostep authentication](https://docs.olostep.com/get-started/authentication)

```sh
git clone https://github.com/kingabzpro/live-docs-mcp.git
cd live-docs-mcp
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

On Windows PowerShell, use `.\.venv\Scripts\Activate.ps1` to activate the environment. Set `OLOSTEP_API_KEY` in the environment that launches your MCP host. The server reads it from the environment.

## Run it with Claude Code

From the project directory, run `python server.py` to check that the server starts. It waits for an MCP message on stdin. Press Ctrl+C when you're done. Claude Code starts its own process when it connects.

Register the server with your virtual environment active.

```sh
claude mcp add --scope local --transport stdio live-docs -- "$PWD/.venv/bin/python" "$PWD/server.py"
claude mcp get live-docs
```

In Windows PowerShell:

```powershell
$python = (Resolve-Path .venv/Scripts/python.exe).Path
$script = (Resolve-Path server.py).Path
claude mcp add --scope local --transport stdio live-docs -- $python $script
claude mcp get live-docs
```

Test from the CLI with a prompt that names the tool. The `--allowedTools` flag authorizes this tool for the run.

```sh
claude -p "Use live-docs to look up HTTPX timeouts on www.python-httpx.org. Explain the four timeout types and cite a source from the tool result." --allowedTools mcp__live-docs__search_docs
```

For other MCP hosts, configure a stdio server that starts the virtual environment's Python executable with the absolute path to `server.py`. Running `python server.py` directly starts a process that waits for MCP messages on stdin.

## How it works

1. [olostep_api.py](olostep_api.py) finds up to four HTTPS pages on the exact docs hostname and fetches their Markdown concurrently.
2. [chunking.py](chunking.py) breaks pages into shorter excerpts using Markdown headings, paragraph breaks, and a size limit.
3. [doc_index.py](doc_index.py) stores excerpts on disk. FTS5 ranks keyword matches with BM25 and weights titles and headings above body text.
4. [server.py](server.py) exposes `search_docs` and refreshes expired entries on demand. After a failed refresh the server may return prior excerpts and flag their source as stale.

| Environment variable | Default |
| --- | --- |
| `OLOSTEP_API_KEY` | Required |
| `LIVE_DOCS_DB` | `~/.live-docs-mcp/docs.sqlite3` |
| `LIVE_DOCS_TTL_SECONDS` | `86400` (24 hours) |

The `search_docs` tool accepts `library`, `topic`, `domain`, and an optional `limit` from 1 to 10. Its response includes the number of cached pages available for the query, ranked excerpts, stale source URLs, and warnings. A hostname can host several versions of the same docs. Include the version in the topic when it matters and check the returned URL.

## Run the tests and benchmark

```sh
python -m unittest discover -s tests -v
python benchmark.py
```

The tests use a simulated Olostep endpoint, real SQLite files, and a stdio client that launches the server. [benchmark.py](benchmark.py) calls the live API and uses Olostep credits. It measures up to three complete trials, each with one cold lookup and ten warm lookups. It reports failed or partial fetch attempts separately and counts outbound requests. The timer covers retrieval and ranking, with host startup and model time outside the measurement.

## References

- [Official MCP Python SDK v2](https://py.sdk.modelcontextprotocol.io/get-started/)
- [Olostep Search](https://docs.olostep.com/features/search) and [Olostep Scrape](https://docs.olostep.com/features/scrapes)
- [SQLite FTS5 and BM25](https://www.sqlite.org/fts5.html#the_bm25_function)
- [Claude Code MCP setup](https://code.claude.com/docs/en/mcp)

[MIT License](LICENSE)
