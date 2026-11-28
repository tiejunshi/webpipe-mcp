# WebPipe MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io) server that exposes the [WebPipe](https://webpipe.ai) web data extraction API as MCP tools, built with [FastMCP](https://github.com/jlowin/fastmcp) and [webpipe-sdk](https://pypi.org/project/webpipe-sdk/).

The WebPipe MCP server provides seven tools:

- **webpipe_verify_auth** — the cheapest real API call; confirms the API key is valid before spending quota. Call it once during setup — not before every scrape
- **webpipe_scrape** — fetch a single page as Markdown, HTML, links, metadata, or schema-guided JSON
- **webpipe_map** — discover all URLs on a site (robots.txt → sitemap → in-page links)
- **webpipe_crawl** — recursively crawl a site; the server polls until the job finishes; results are kept for 24 hours
- **webpipe_crawl_start / webpipe_crawl_status** — the same crawl as a non-blocking pair: `start` returns a job id immediately, `status` fetches progress/results by id later (results kept 24 hours). Best for long crawls — a timeout never loses the job
- **webpipe_browser** — a persistent headless browser session that can click, fill forms, scroll, screenshot, inject cookies, and scrape JavaScript-heavy pages

### How to choose a tool

| You need | Use |
| --- | --- |
| Content of one known URL | `webpipe_scrape` |
| Which pages exist on a site | `webpipe_map` |
| Many pages from a site (bulk) | `webpipe_crawl` (blocking) or `crawl_start` + `crawl_status` (long jobs) |
| Login / clicking / forms / screenshots / JS-only pages | `webpipe_browser` |
| Check the key works | `webpipe_verify_auth` (once per troubleshooting session) |

Every tool returns errors as a readable string with a recommended recovery step instead of raising — including hints for auth (401), rate limit (429), bad request (400), expired crawl results, transient network failures, and known server error codes (concurrent-session limit, blocked intranet addresses, selector issues). Each error also states whether retrying the same call can help.

## Get your API key

Sign up at [webpipe.ai](https://webpipe.ai) and create a key at https://webpipe.ai/api-keys.html.

The key resolves in this order (highest first):

1. The explicit `api_key` argument passed to a tool call.
2. The `WEBPIPE_API_KEY` environment variable.

## Local MCP

### Prerequisites

- Python 3 with `pip`
- A WebPipe API key (see above)

### Installation

```bash
git clone https://github.com/tiejunshi/webpipe-mcp.git
cd webpipe-mcp
pip install -r requirements.txt
```

This installs two dependencies: `webpipe-sdk>=0.1.2,<0.2` and `fastmcp>=4.0,<5.0`.
The ranges are deliberate: this server relies on some SDK internals
(`client._http`, `BrowserSession` signatures), so minor-version upgrades must
be verified before use. On startup the server checks the installed SDK
version and exits with a clear error when it is outside the tested range.

### Running

**stdio mode** (the only supported mode; local MCP clients launch it via command + args):

```bash
export WEBPIPE_API_KEY=your-webpipe-api-key   # Windows: set WEBPIPE_API_KEY=...
python server.py
```

### Connect to Claude Code (local)

```bash
claude mcp add webpipe --env WEBPIPE_API_KEY=your-webpipe-api-key \
  -- python /absolute/path/to/webpipe-mcp/server.py
```

### JSON-configured clients

The template below follows **Claude Desktop's config file format** (`mcpServers` + `command`/`args`/`env` — the de-facto stdio template most clients copy):

```json
{
  "mcpServers": {
    "webpipe": {
      "command": "python",
      "args": ["/absolute/path/to/webpipe-mcp/server.py"],
      "env": { "WEBPIPE_API_KEY": "your-webpipe-api-key" }
    }
  }
}
```

Other agents use the same shape but different file locations:

| Agent | Config file |
| --- | --- |
| Claude Code | `.mcp.json` (project) or `~/.claude.json` |
| Cursor | `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project) |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` |
| Claude Desktop | `%APPDATA%\Claude\claude_desktop_config.json` (Windows) / `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) |
| Cline | "MCP Servers" panel in the Cline UI |
| VS Code (Copilot) | `.vscode/mcp.json` — note the top-level key is `"servers"`, not `"mcpServers"` |
| Gemini CLI | `~/.gemini/settings.json` |

### Verify

After connecting, run:

```text
webpipe_verify_auth()
```

Expected: `{"authenticated": true, ...}`. Then try:

```text
webpipe_scrape(url="https://example.com")
```

Expected: a payload whose Markdown contains "Example Domain".

## Tools

### webpipe_verify_auth

Confirms the API key is valid with one minimal real call (fetches metadata of example.com). Use it first during setup, and after fixing any authentication problem.

| Parameter | Type | Notes |
| --- | --- | --- |
| `api_key` | string | Overrides `WEBPIPE_API_KEY` |
| `base_url` | string | Overrides `WEBPIPE_API_URL` |

### webpipe_scrape

Fetch a single page. Returns a `Document` with the requested formats filled in and the rest `null`.

| Parameter | Type | Notes |
| --- | --- | --- |
| `url` | string | Target page URL (required) |
| `formats` | string[] | Any of `markdown`, `html`, `rawHtml`, `links`, `metadata`, `json`. Default `["markdown"]` |
| `json_schema` | object | When `formats` includes `json`: JSON Schema defining the fields to extract. Supports the `x-source` extension |
| `use_proxy` | bool | Enable the backend proxy pool (anti-bot sites) |
| `proxy` | string | Custom proxy address. `http://` / `https://` only (no socks5) |
| `cookie` | string | Cookie string in header format |
| `api_key` / `base_url` | string | Same as above |

### webpipe_map

Discover all URLs on a site. Returns a list of `{ url, title, description }`.

| Parameter | Type | Notes |
| --- | --- | --- |
| `url` | string | Site root URL (required) |
| `limit` | int | Max results. Default 5000, max 50000. Pass a small limit for large sites — results go into the agent context |
| `search` | string | Keyword filter matched against URL, title AND description (substring match, relevance-sorted). Path fragments like `/blog/` work; regex/exclusion filters are not supported (use `webpipe_crawl` with `exclude_paths`) |
| `sitemap` | string | `include` / `only` / `exclude`. Default `include` |
| `same_domain` | bool | Only same-domain links. Default `true` |
| `use_proxy` / `proxy` / `cookie` / `api_key` / `base_url` | | Same as above |

### webpipe_crawl

Crawl a site recursively. Blocks until the job finishes (same behavior as the SDK); results are kept for 24 hours. Returns a `CrawlJob` (`status`, `total`, `completed`, `data`, `errors`, `expires_at`).

| Parameter | Type | Notes |
| --- | --- | --- |
| `url` | string | Start URL (required) |
| `limit` | int | Max pages. Default 100, max 10000 |
| `poll_interval` | float | Polling interval in seconds. Default 2.0 |
| `timeout` | float | Overall timeout in seconds; unlimited by default |
| `max_discovery_depth` | int | URL discovery depth |
| `include_paths` / `exclude_paths` | string[] | Regex arrays: only crawl / skip matching paths |
| `allow_subdomains` | bool | Default `false` |
| `allow_external_links` | bool | Default `false` |
| `crawl_entire_domain` | bool | Crawl the entire domain |
| `ignore_query_params` | bool | Ignore URL query parameters |
| `sitemap` | string | `include` / `skip` / `only` |
| `delay` | int | Delay per request in milliseconds. Default 0 |
| `max_concurrency` | int | 1–10. Default 3 |
| `scrape_formats` | string[] | Formats scraped per page. Default `["markdown"]` |
| `use_proxy` / `proxy` / `cookie` / `api_key` / `base_url` | | Same as above |

Always pass a finite `timeout` and a small `limit` for large sites. Results larger than ~100 KB are protected automatically: each page is saved as a `.md` file (default: the `artifacts/` directory next to `server.py`; set `WEBPIPE_ARTIFACT_DIR` to customize the path) and the response carries a file manifest. If saving fails, pages fall back to a 2 KB preview with a warning.

For long-running crawls prefer the non-blocking pair:

### webpipe_crawl_start / webpipe_crawl_status

`webpipe_crawl_start(url, ...)` takes the same crawl options as `webpipe_crawl` but returns the job id immediately instead of polling. `webpipe_crawl_status(job_id, include_data)` fetches progress (pass `include_data=false` for a cheap status-only check) or the full results — kept server-side for 24 hours after completion, so a timeout or lost connection never costs a blind re-run.

### webpipe_browser

A persistent headless browser. Three usage patterns:

- **One-shot:** omit `session_id` — a session is created at `url`, all `actions` run in order, the page is scraped, and the session closes automatically. When passing `actions`, set `formats` explicitly if you also want the page content — action-only calls skip the final scrape (it would be an extra billed call you did not ask for)
- **Persistent session:** set `auto_close=false` — the response carries a `session_id`; pass it on the next call to keep browser state (login, cookies) across calls. Follow-up calls that pass `session_id` keep the session open by default; pass `auto_close=true` explicitly when you are done with it
- **Reusable login:** pass `session_name` together with `auto_close=false` — the logged-in state is saved under that name and can be restored later. This (not a bare `session_id`) is the right way to keep login state across tasks

**Session rules (server-side):**

- A session auto-destroys after **5 minutes of inactivity** (status `expired`)
- Total lifetime defaults to **600s**; pass `ttl` (600–3600 seconds) for interactive tasks longer than 10 minutes
- Concurrent running-session limits depend on the account plan (free tier: 2); session creation is rate-limited (~60s apart)

**Cookie injection** accepts either a header string (`name=val; name2=val2`) or a JSON array string (`[{"name": "...", "value": "..."}]`). Structured injection is applied after the session is running via the dedicated cookies endpoint — this is the reliable path for cookies with reserved-name prefixes (e.g. Google's `__Secure-` cookies). `cookie_action="get"` reads a session's cookies, `cookie_action="clear"` empties them.

| Parameter | Type | Notes |
| --- | --- | --- |
| `url` | string | Start URL when creating the session (ignored if `session_id` is given) |
| `session_id` | string | Operate on an existing session instead of creating one |
| `actions` | list[object] | Interactions executed in order, e.g. `{"type": "click", "selector": "#more"}` |
| `navigate_url` | string | Navigate to this URL and scrape it |
| `formats` | string[] | Formats of the final scrape. Default `["markdown"]` |
| `scroll_to_bottom` | bool | Scroll to the bottom before scraping |
| `max_scrolls` | int | Max scroll rounds (≤ 30) |
| `scroll_wait` | int | Wait in milliseconds after each scroll |
| `scroll_step` | int | Pixels per scroll |
| `cookie` | string | Header string or JSON array string (see above) |
| `cookie_action` | string | `"get"` returns the session's cookies; `"clear"` empties them |
| `proxy` | string | Custom proxy used when creating the session |
| `session_name` | string | Persistence name for saving/reusing a logged-in session |
| `ttl` | int | Total session lifetime in seconds (600–3600). Default 600 |
| `auto_close` | bool | Close the session when done. Default `true` for new sessions, `false` when reusing a `session_id` |
| `api_key` / `base_url` | string | Same as above |

Supported action types: `click`, `fill`, `select`, `press`, `scroll`, `wait`, `wait_for`, `hover`, `check`, `screenshot`, `evaluate`. Actions run sequentially; a failing action records an `error` for that step and the remaining actions still run.

Screenshots: every screenshot is saved as a PNG file (default: the `artifacts/` directory next to `server.py`; set the `WEBPIPE_ARTIFACT_DIR` env var to customize the path) and the result carries the file path instead of inline base64 — a full-page PNG can be megabytes of context otherwise. If saving fails, the base64 image is returned with a warning instead.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `WEBPIPE_API_KEY` | API key used when a tool call does not pass `api_key` explicitly |
| `WEBPIPE_API_URL` | API base URL override. Default: `https://api.web2json.ai` |
| `WEBPIPE_ARTIFACT_DIR` | Custom directory for saving screenshots (PNG) and large crawl results (per-page `.md` files). Default: `artifacts/` next to `server.py` |

## Error handling

Tools never raise. Failures return a single readable string prefixed with:

- `❌` — auth (401), bad request (400), forbidden (403), not found (404), server error
- `⚠️` — rate limit (429)
- `🌐` — network error reaching `api.web2json.ai` (the SDK already retried internally)
- `🔴` — backend / crawl / poll-timeout errors

Each message includes a `Recovery:` line (e.g. fix `WEBPIPE_API_KEY` and confirm with `webpipe_verify_auth` after a 401; back off and lower `max_concurrency`/`limit` after a 429; a session-expired error explains the 5-minute idle rule and points to `session_name`) and states whether the same call is safe to retry.

## Acknowledgments

- [Model Context Protocol](https://modelcontextprotocol.io) for the MCP specification
- [FastMCP](https://github.com/jlowin/fastmcp) for the Python MCP framework
