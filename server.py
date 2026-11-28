"""
WebPipe MCP Server — exposes the WebPipe API (https://webpipe.ai) as MCP tools
for AI agents.

Usage:
  # stdio mode (local MCP clients connect via command + args)
  python server.py

Auth:
  Set the WEBPIPE_API_KEY environment variable, or pass api_key per call.
  Get a key at https://webpipe.ai/api-keys.html
"""

from __future__ import annotations

__version__ = "1.1.0"

import base64
import os
import sys
import json
from datetime import datetime
from typing import Any, Optional, Sequence

from fastmcp import FastMCP
from webpipe import (
    WebpipeClient,
    WebpipeError,
    AuthenticationError,
    RateLimitError,
    NotFoundError,
    BadRequestError,
    ForbiddenError,
    ServerError,
    CrawlError,
    PollTimeoutError,
)

# ---------------------------------------------------------------------------
# MCP instance
# ---------------------------------------------------------------------------

_INSTRUCTIONS = """WebPipe (https://webpipe.ai) turns any web page into clean, agent-ready data
through one hosted API — no browser infrastructure, no proxy management, no
HTML parsing on your side.

WHY WEBPIPE
- One API key, seven tools: everything runs server-side at api.web2json.ai.
- Handles JavaScript-rendered pages, anti-bot sites (optional proxy pool), and
  sitemap-based site discovery for you.
- Structured output: Markdown by default, or schema-guided JSON extraction.
- Persistent headless browser sessions: log in once, reuse the session.

WHICH TOOL FOR WHICH TASK
1. webpipe_verify_auth — call this FIRST when unsure whether the API key is
   valid. It is the cheapest way to confirm authentication works.
2. webpipe_scrape — you know the exact URL and need its content once.
   Returns Markdown/HTML/links/metadata, or JSON fields guided by json_schema.
3. webpipe_map — you know the site but not which pages you need. Discovers
   URLs via robots.txt -> sitemap -> in-page links before scraping anything.
4. webpipe_crawl — you need many pages from a site or section. Runs as an
   async job; this server polls until it finishes (default limit 100 pages).
   Results are kept for 24 hours. For long crawls prefer 4b instead.
4b. webpipe_crawl_start + webpipe_crawl_status — same crawl options but
   non-blocking: start returns a job id immediately, status fetches
   progress/results by id (kept 24 hours). A timeout never loses the job.
5. webpipe_browser — the page needs JavaScript interaction: login, clicking,
   filling forms, screenshots, infinite scroll. Sessions can persist across
   calls via session_id / session_name.
   Session rules: idle >5 min destroys the session (status "expired");
   total lifetime defaults to 600s — pass ttl (600-3600) for long tasks;
   concurrent-session caps depend on the account plan (free tier: 2), and
   session creation is rate-limited (~60s apart).

OUTPUT FORMAT
Every tool returns a JSON string. Successful calls return the model payload
shown in each tool's description. Failed calls return a single human-readable
error string prefixed with one of: ❌ (auth/param/server), ⚠️ (rate limit),
🌐 (network), 🔴 (backend). Tools never raise; inspect the returned text.

ERRORS AND RECOMMENDED RECOVERY
- ❌ API Key invalid or expired (HTTP 401): the key is missing/wrong. Fix the
  WEBPIPE_API_KEY env var (or pass api_key), then confirm with
  webpipe_verify_auth before retrying the original call.
- ⚠️ Rate limit (HTTP 429): wait a few seconds and retry; back off
  exponentially if it repeats. Reduce crawl concurrency (max_concurrency) or
  page count (limit) for crawl-heavy workloads.
- ❌ Bad request (HTTP 400): a tool argument is invalid. Re-check required
  `url` and optional parameter formats, then retry with corrected arguments.
- ❌ Not found (HTTP 404): a crawl job ID or resource does not exist or has
  expired (crawl results are kept 24 hours). Re-run the crawl if needed.
- ❌ Forbidden (HTTP 403): the key has no access to that resource/plan.
- 🌐 Network error: transient SSL/proxy flakiness between this machine and
  api.web2json.ai. The SDK already retried internally; wait briefly and retry
  once. If it persists, check outbound connectivity/proxy settings.
- 🔴 Server/crawl/poll-timeout errors: backend-side problem. Retry later, or
  reduce scope (smaller `limit`, shallower depth, exclude heavy paths).

TYPICAL FLOW
webpipe_verify_auth -> webpipe_map (find pages) -> webpipe_scrape (get data).
Escalate to webpipe_crawl for bulk needs, webpipe_browser for JS-gated pages.
"""

mcp = FastMCP(
    name="webpipe",
    instructions=_INSTRUCTIONS,
    version=__version__,  # 与 __version__ 单一来源同步，防版本漂移
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_API_KEY_ENV = "WEBPIPE_API_KEY"
_BASE_URL_ENV = "WEBPIPE_API_URL"


def _get_client(api_key: Optional[str] = None, base_url: Optional[str] = None) -> WebpipeClient:
    """Build a WebpipeClient: explicit args > env vars > SDK default base_url."""
    key = api_key or os.environ.get(_API_KEY_ENV)
    if not key:
        raise ValueError(
            f"Missing API key. Set the {_API_KEY_ENV} environment variable or pass api_key.\n"
            f"Get a key at https://webpipe.ai/api-keys.html"
        )
    url = base_url or os.environ.get(_BASE_URL_ENV)  # SDK default: https://api.web2json.ai
    kwargs: dict[str, Any] = {"api_key": key}
    if url:
        kwargs["base_url"] = url
    return WebpipeClient(**kwargs)


_RETRY_HINT = "（此错误可重试：等待后重试同一调用）"
_NO_RETRY_HINT = "（此错误不可重试：需修正参数或目标后再调用）"

# 服务端（enter/节点侧）JSON-RPC 错误码 → 精确恢复指引。
# 依据《Center 与节点侧状态码、错误信息汇总》。以错误消息子串匹配——SDK 会把
# 服务端错误包成不同异常类型，消息文本才是稳定锚点。未命中的错误回落到
# isinstance 分类链（现状行为）。服务端新增错误码时只改这张表。
_SERVER_ERROR_HINTS = [
    {
        "match": "当前用户没有该浏览器上下文",  # Center 8106
        "browser": (
            "会话不存在、已销毁（空闲 5 分钟或达到总寿命上限，默认 600 秒）"
            "或不属于当前账号。"
            "请新建会话；如需保留登录态，创建时传 session_name 保存，之后按名字恢复"
        ),
        "default": "资源不存在或不属于当前账号，确认 ID 是否正确",
        "retryable": False,
    },
    {
        "match": "浏览器上下文数量已达上限",  # 节点 3001
        "default": (
            "并发会话已达当前套餐上限（免费版 2 个 running，付费版更高）。"
            "关闭不再用的会话（调用时 auto_close=true），或等待既有会话过期"
            "（空闲 5 分钟）后再新建"
        ),
        "retryable": False,
    },
    {
        "match": "目标地址已被安全策略拦截",  # 节点 4001
        "default": (
            "目标地址（内网 IP / localhost / 受限地址）被服务端安全策略拒绝——"
            "WebPipe 仅支持公网地址。请改用公网 URL"
        ),
        "retryable": False,
    },
    {
        "match": "暂不支持直接访问文件下载链接",  # 节点 4002
        "default": (
            "主文档导航触发附件下载不受支持。改为抓取该下载页的 URL，"
            "或在 browser 会话中用 evaluate 提取下载链接"
        ),
        "retryable": False,
    },
    {
        "match": "No element found",  # 节点 2008
        "default": (
            "选择器未匹配到元素。先用 evaluate(\"!!document.querySelector('...')\")"
            " 确认元素存在，或加 wait_for 等待页面渲染完成"
        ),
        "retryable": False,
    },
    {
        "match": "不是唯一的，不能进行操作",  # 节点 2009
        "default": (
            "选择器匹配到多个元素。使用更精确的 selector（如 :nth-of-type、"
            "更长的层级路径）保证唯一性"
        ),
        "retryable": False,
    },
    {
        "match": "请检查你的选择器格式",  # 节点 2010
        "default": "选择器语法无效，检查 CSS selector 格式后重试",
        "retryable": False,
    },
    {
        "match": "浏览器连接已断开",  # 节点 3005
        "default": "会话的底层浏览器已断开（可能被服务端回收）。请新建会话",
        "retryable": False,
    },
    {
        "match": "no healthy node available",  # Center 8101
        "default": "服务端暂无可用节点（容量问题），稍等后重试即可",
        "retryable": True,
    },
    {
        "match": "resource node unavailable",  # Center 8103
        "default": "服务端节点暂不可用（转发失败或预算耗尽），稍等后重试即可",
        "retryable": True,
    },
    {
        "match": "当前用户没有该登录态",  # Center 8107
        "default": (
            "登录态不存在或不属于当前账号。先用 webpipe_browser 建立"
            " session_name 保存登录态，再按名字恢复"
        ),
        "retryable": False,
    },
]


def _server_error_hint(
    e: Exception, context: Optional[str] = None
) -> Optional[tuple[str, bool]]:
    """按错误消息子串匹配服务端错误码表；返回 (recovery 文案, retryable) 或 None。

    C31：context（如 "browser"）若命中条目里的同名分叉文案则优先用之，
    否则回落 entry["default"]——修复 8106 的 browser 专属文案从未生效的问题。
    """
    text = str(e)
    for entry in _SERVER_ERROR_HINTS:
        if entry["match"] in text:
            hint = entry.get(context) if context else None
            return (hint or entry["default"]), entry["retryable"]
    return None


def _friendly_error(e: Exception, context: Optional[str] = None) -> str:
    """Convert SDK exceptions into agent-friendly text with recovery hints.

    C12 三层：① 服务端错误码消息匹配（_SERVER_ERROR_HINTS，最精确）；
    ② SDK 异常类型分类（现状行为）；③ 统一标注可重试性。
    context（"browser"/"crawl"/"scrape"/"map"/"auth"）仅影响个别分叉文案；
    不传 context 时行为与旧版一致。
    """

    def _with_retry(text: str, retryable: bool) -> str:
        return text + _RETRY_HINT if retryable else text + _NO_RETRY_HINT

    # ① 服务端错误码精确匹配（SDK 包装后消息文本是稳定锚点）
    matched = _server_error_hint(e, context)
    if matched:
        hint, retryable = matched
        return _with_retry(f"❌ Request failed: {e}\nRecovery: {hint}.", retryable)

    # ② SDK 异常类型分类
    if isinstance(e, AuthenticationError):
        return (
            f"❌ API key is invalid or expired: {e}\n"
            f"Recovery: fix the {_API_KEY_ENV} environment variable (or pass api_key), "
            f"then confirm with webpipe_verify_auth before retrying. "
            f"Get a key at https://webpipe.ai/api-keys.html{_NO_RETRY_HINT}"
        )
    if isinstance(e, RateLimitError):
        return (
            f"⚠️ Rate limit exceeded (429): {e}\n"
            f"Recovery: wait a few seconds and retry with backoff. For crawl-heavy "
            f"workloads, lower max_concurrency or limit.{_RETRY_HINT}"
        )
    if isinstance(e, NotFoundError):
        if context == "browser":
            return (
                f"❌ Browser session not found: {e}\n"
                f"Recovery: the session has been destroyed (idle 5 minutes or "
                f"lifetime cap: ttl 600-3600s) or never existed. Create a new "
                f"session; persist login state via session_name for reuse."
                f"{_NO_RETRY_HINT}"
            )
        return (
            f"❌ Resource not found or expired: {e}\n"
            f"Recovery: crawl results are kept 24 hours — re-run the crawl if the job expired."
            f"{_NO_RETRY_HINT}"
        )
    if isinstance(e, BadRequestError):
        return (
            f"❌ Bad request: {e}\n"
            f"Recovery: re-check the required `url` and optional parameter formats, then retry."
            f"{_NO_RETRY_HINT}"
        )
    if isinstance(e, ForbiddenError):
        return (
            f"❌ Forbidden: {e}\n"
            f"Recovery: your API key has no access to this resource or feature. "
            f"Check your plan at https://webpipe.ai{_NO_RETRY_HINT}"
        )
    if isinstance(e, (ServerError, CrawlError, PollTimeoutError)):
        return (
            f"🔴 Server-side error: {e}\n"
            f"Recovery: retry later, or reduce scope (smaller limit, shallower depth, "
            f"exclude heavy paths).{_RETRY_HINT}"
        )
    if isinstance(e, WebpipeError):
        return f"❌ WebPipe API error: {e}"
    try:
        import httpx

        if isinstance(e, httpx.TransportError):
            return (
                f"🌐 Network error (SDK already retried internally): {type(e).__name__}: {e}\n"
                f"Recovery: wait briefly and retry once. If it persists, check outbound "
                f"connectivity/proxy to api.web2json.ai from this machine.{_RETRY_HINT}"
            )
    except ImportError:
        pass
    if isinstance(e, ValueError):
        return str(e)
    return f"❌ Unknown error: {type(e).__name__}: {e}"


def _plain(obj: Any) -> Any:
    """Recursively convert pydantic models / lists / dicts into JSON-safe objects.

    SDK returns both single models (Document, CrawlJob) and model lists
    (map returns list[MapLink]), so handle all shapes.
    """
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, (list, tuple)):
        return [_plain(i) for i in obj]
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    return obj


def _to_text(obj: Any) -> str:
    """Serialize SDK results into a JSON string for the agent."""
    return json.dumps(_plain(obj), ensure_ascii=False, indent=2, default=str)


# ---------------------------------------------------------------------------
# crawl payload protection
# ---------------------------------------------------------------------------

_CRAWL_PAYLOAD_LIMIT = 100 * 1024   # 序列化后超过此值启动大结果防护
_CRAWL_PAGE_PREVIEW = 2 * 1024      # 未配置落盘时每页保留的预览字符数


def _artifact_dir() -> str:
    """C30：落盘目录。env 指定则用之（自定义路径），否则默认 server.py
    所在目录下的 artifacts/ —— 普通用户零配置即可享受截图/大结果落盘。"""
    env_dir = os.environ.get("WEBPIPE_ARTIFACT_DIR", "").strip()
    if env_dir:
        return env_dir
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "artifacts")


def _protect_crawl_payload(payload: Any) -> Any:
    """crawl 大结果 context 防护（≤100KB 原样返回，默认行为不变）。

    - ≤100KB：逐字节不变（绝大多数小 crawl 的既有行为）。
    - >100KB：每页完整落盘为 .md 文件（目录默认 server 目录 artifacts/，
      env WEBPIPE_ARTIFACT_DIR 可自定义），data 改为文件清单
      （url/title/chars/saved_to），context 只剩清单。
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return payload
    try:
        size = len(json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        return payload
    if size <= _CRAWL_PAYLOAD_LIMIT:
        return payload

    pages = [p if isinstance(p, dict) else {"content": p} for p in payload["data"]]
    artifact_dir = _artifact_dir()
    if artifact_dir:
        try:
            os.makedirs(artifact_dir, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            files = []
            for i, page in enumerate(pages):
                content = str(page.get("content") or page.get("markdown") or "")
                path = os.path.join(artifact_dir, f"crawl_{ts}_{i:03d}.md")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                files.append({
                    "index": i,
                    "url": page.get("url"),
                    "title": page.get("title"),
                    "chars": len(content),
                    "saved_to": os.path.abspath(path),
                })
            protected = {k: v for k, v in payload.items() if k != "data"}
            protected["data"] = files
            protected["data_saved_to_files"] = True
            protected["note"] = (
                f"crawl 结果过大（{size // 1024} KB），{len(pages)} 页完整内容已落盘；"
                f"data 改为文件清单，用 saved_to 路径按需读取单页"
            )
            return protected
        except Exception:
            pass  # 落盘失败 → 回退到截断，不吞错也不阻塞返回

    truncated = []
    for page in pages:
        content = str(page.get("content") or page.get("markdown") or "")
        if len(content) > _CRAWL_PAGE_PREVIEW:
            truncated.append({
                **{k: v for k, v in page.items()
                   if k not in ("content", "markdown")},
                "content": content[:_CRAWL_PAGE_PREVIEW],
                "content_truncated": True,
                "full_chars": len(content),
            })
        else:
            truncated.append(page)
    payload["data"] = truncated
    payload["data_truncated"] = True
    payload["warning"] = (
        f"crawl 结果过大（{size // 1024} KB）且落盘失败，每页内容已截断为"
        f"前 2 KB 预览；请检查 artifacts 目录可写性（env WEBPIPE_ARTIFACT_DIR "
        f"可自定义路径），或调小 limit / 用 include_paths 缩小范围"
    )
    return payload


# ---------------------------------------------------------------------------
# MCP tool 0: webpipe_verify_auth
# ---------------------------------------------------------------------------

@mcp.tool()
def webpipe_verify_auth(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Confirm that the WebPipe API key is valid and the service is reachable.

    Makes one minimal real API call (fetch metadata of example.com). Use this
    FIRST during setup, or after fixing authentication problems, before
    spending quota on larger calls.

    WHEN TO CALL — at most once per troubleshooting session: during initial
    setup (tools not loading / 401 errors) or after changing the API key.
    Do NOT call it before every scrape; it consumes one API request each
    time and repeated calls during a healthy session add no information.
    Normal scraping flows never need a preceding verify.

    Args:
        api_key: WebPipe API key. Defaults to env var WEBPIPE_API_KEY.
        base_url: API base URL. Defaults to https://api.web2json.ai.

    Returns:
        On success, a JSON confirmation, e.g.:
        {
          "authenticated": true,
          "message": "WebPipe authentication OK",
          "checked_url": "https://example.com",
          "page_title": "Example Domain"
        }
        On failure, an error string prefixed with ❌ (see recovery hints inside).
    """
    client = None
    try:
        client = _get_client(api_key, base_url)
        doc = client.scrape("https://example.com", formats=["metadata"])
        meta = doc.metadata if doc else None
        return json.dumps(
            {
                "authenticated": True,
                "message": "WebPipe authentication OK",
                "checked_url": "https://example.com",
                "page_title": getattr(meta, "title", None),
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        return _friendly_error(e, context="auth")
    finally:
        # 本地 HTTP 客户端随调用结束释放，避免长驻 stdio 进程连接泄漏
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# MCP tool 1: webpipe_scrape
# ---------------------------------------------------------------------------

@mcp.tool()
def webpipe_scrape(
    url: str,
    formats: Optional[list[str]] = None,
    json_schema: Optional[dict[str, Any]] = None,
    use_proxy: Optional[bool] = None,
    proxy: Optional[str] = None,
    cookie: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Scrape a single web page into Markdown / HTML / links / metadata / structured JSON.

    Use when you know the exact URL and need its content once. For
    JavaScript-heavy pages or login-gated content, prefer webpipe_browser.

    Args:
        url: Target page URL (required).
        formats: Output formats, any of: markdown, html, rawHtml, links, metadata, json. Default ["markdown"].
        json_schema: When formats includes "json": JSON Schema defining fields to extract. Supports the "x-source" extension.
        use_proxy: Enable the backend proxy pool (for anti-bot sites).
        proxy: Custom proxy address (takes precedence over use_proxy).
        cookie: Cookie string in header format.
        api_key: WebPipe API key. Defaults to env var WEBPIPE_API_KEY.
        base_url: API base URL. Defaults to https://api.web2json.ai.

    Returns:
        JSON string of a Document. With default formats, e.g.:
        {
          "markdown": "# Example Domain\\n\\nThis domain is for use in illustrative examples...",
          "html": null,
          "rawHtml": null,
          "links": null,
          "metadata": {
            "title": "Example Domain",
            "description": null,
            "sourceURL": "https://example.com",
            "statusCode": 200
          },
          "json": null
        }
        Requested formats are filled in; others stay null. On failure, an
        error string with recovery hints (see server instructions).
    """
    client = None
    try:
        client = _get_client(api_key, base_url)
        doc = client.scrape(
            url,
            formats=formats,
            json_schema=json_schema,
            use_proxy=use_proxy,
            proxy=proxy,
            cookie=cookie,
        )
        return _to_text(doc)
    except Exception as e:
        return _friendly_error(e, context="scrape")
    finally:
        # 本地 HTTP 客户端随调用结束释放，避免长驻 stdio 进程连接泄漏
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# MCP tool 2: webpipe_map
# ---------------------------------------------------------------------------

@mcp.tool()
def webpipe_map(
    url: str,
    limit: Optional[int] = None,
    search: Optional[str] = None,
    sitemap: Optional[str] = None,
    same_domain: Optional[bool] = None,
    use_proxy: Optional[bool] = None,
    proxy: Optional[str] = None,
    cookie: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Discover all URLs on a site (robots.txt -> sitemap -> in-page links).

    Use when you know the site but not which pages you need. Run this before
    scraping to pick the right URLs.

    Args:
        url: Target site root URL (required).
        limit: Max number of links returned. Default 5000, max 50000. Large
            sites can return tens of KB of links into your context — pass a
            small limit when you only need a handful of pages.
        search: Keyword filter matched against URL, title AND description
            (relevance-sorted results). Confirmed against the current server
            API: URL paths DO participate, e.g. search="/blog/" finds
            /blog/* links. Note it is substring matching, not regex —
            exclusion ("all pages EXCEPT /tag/") is not supported; use
            webpipe_crawl with exclude_paths instead.
        sitemap: Sitemap strategy: include / only / exclude. Default include.
        same_domain: Only return same-domain links. Default true.
        use_proxy: Enable the backend proxy pool.
        proxy: Custom proxy address — http:// and https:// only (socks5 is
            not supported; use use_proxy=true with a configured proxy pool
            instead). Takes priority over the proxy pool; when omitted the
            system decides automatically.
        cookie: Cookie string in header format.
        api_key: WebPipe API key.
        base_url: API base URL.

    Returns:
        JSON array of link objects, e.g.:
        [
          {
            "url": "https://example.com/docs/getting-started",
            "title": "Getting Started",
            "description": "How to install and make your first request"
          },
          {
            "url": "https://example.com/pricing",
            "title": "Pricing",
            "description": null
          }
        ]
        `title`/`description` may be null. On failure, an error string with
        recovery hints (see server instructions).
    """
    client = None
    try:
        client = _get_client(api_key, base_url)
        links = client.map(
            url,
            limit=limit,
            search=search,
            sitemap=sitemap,  # type: ignore[arg-type]
            same_domain=same_domain,
            use_proxy=use_proxy,
            proxy=proxy,
            cookie=cookie,
        )
        return _to_text(links)
    except Exception as e:
        return _friendly_error(e, context="map")
    finally:
        # 本地 HTTP 客户端随调用结束释放，避免长驻 stdio 进程连接泄漏
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# MCP tool 3: webpipe_crawl
# ---------------------------------------------------------------------------


def _build_crawl_options(
    limit: Optional[int],
    max_discovery_depth: Optional[int],
    include_paths: Optional[list[str]],
    exclude_paths: Optional[list[str]],
    allow_subdomains: Optional[bool],
    allow_external_links: Optional[bool],
    crawl_entire_domain: Optional[bool],
    ignore_query_params: Optional[bool],
    sitemap: Optional[str],
    delay: Optional[int],
    max_concurrency: Optional[int],
    scrape_formats: Optional[list[str]],
    use_proxy: Optional[bool],
    proxy: Optional[str],
    cookie: Optional[str],
) -> dict[str, Any]:
    """Assemble crawl options (**options are passed through to the SDK)."""
    options: dict[str, Any] = {}
    if limit is not None:
        options["limit"] = limit
    if max_discovery_depth is not None:
        options["max_discovery_depth"] = max_discovery_depth
    if include_paths is not None:
        options["include_paths"] = include_paths
    if exclude_paths is not None:
        options["exclude_paths"] = exclude_paths
    if allow_subdomains is not None:
        options["allow_subdomains"] = allow_subdomains
    if allow_external_links is not None:
        options["allow_external_links"] = allow_external_links
    if crawl_entire_domain is not None:
        options["crawl_entire_domain"] = crawl_entire_domain
    if ignore_query_params is not None:
        options["ignore_query_params"] = ignore_query_params
    if sitemap is not None:
        options["sitemap"] = sitemap
    if delay is not None:
        options["delay"] = delay
    if max_concurrency is not None:
        options["max_concurrency"] = max_concurrency
    if scrape_formats is not None:
        options["scrape_options"] = {"formats": scrape_formats}
    if use_proxy is not None:
        options["use_proxy"] = use_proxy
    if proxy is not None:
        options["proxy"] = proxy
    if cookie is not None:
        options["cookie"] = cookie
    return options


@mcp.tool()
def webpipe_crawl(
    url: str,
    limit: Optional[int] = None,
    poll_interval: Optional[float] = None,
    timeout: Optional[float] = None,
    max_discovery_depth: Optional[int] = None,
    include_paths: Optional[list[str]] = None,
    exclude_paths: Optional[list[str]] = None,
    allow_subdomains: Optional[bool] = None,
    allow_external_links: Optional[bool] = None,
    crawl_entire_domain: Optional[bool] = None,
    ignore_query_params: Optional[bool] = None,
    sitemap: Optional[str] = None,
    delay: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    scrape_formats: Optional[list[str]] = None,
    use_proxy: Optional[bool] = None,
    proxy: Optional[str] = None,
    cookie: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Crawl an entire site recursively (async job; this tool polls until done).

    Use when you need many pages from a site or section. Blocks until the
    crawl finishes or times out (same behavior as the SDK). Results are kept
    for 24 hours. For large sites, cap `limit` and use include/exclude_paths.
    For long-running crawls prefer webpipe_crawl_start +
    webpipe_crawl_status instead: they are non-blocking and a timeout never
    loses the job (results retrievable by job id for 24 hours).

    IMPORTANT — always pass a finite `timeout` (e.g. 120) and a small `limit`
    for large sites. Without `timeout` the call blocks until the whole crawl
    finishes, which can be very long; a large `limit` returns all pages in one
    payload and can overflow the agent's context window.

    Args:
        url: Start URL (required).
        limit: Max pages to crawl. Default 100, max 10000.
        poll_interval: Polling interval in seconds. Default 2.0.
        timeout: Overall timeout in seconds. Unlimited by default.
        max_discovery_depth: URL discovery depth.
        include_paths: Regex array; only crawl matching paths.
        exclude_paths: Regex array; skip matching paths.
        allow_subdomains: Allow subdomains. Default false.
        allow_external_links: Allow external links. Default false.
        crawl_entire_domain: Crawl the entire domain.
        ignore_query_params: Ignore URL query parameters.
        sitemap: Sitemap strategy: include / skip / only.
        delay: Delay per request in milliseconds. Default 0.
        max_concurrency: Max concurrency 1-10. Default 3.
        scrape_formats: Formats scraped per page. Default ["markdown"].
        use_proxy: Enable the proxy pool.
        proxy: Custom proxy.
        cookie: Cookie string in header format.
        api_key: WebPipe API key.
        base_url: API base URL.

    Returns:
        JSON string of a CrawlJob, e.g.:
        {
          "status": "completed",
          "total": 12,
          "completed": 12,
          "data": [
            {
              "markdown": "# Pricing\\n\\n...",
              "html": null,
              "rawHtml": null,
              "links": null,
              "metadata": { "title": "Pricing", "sourceURL": "https://example.com/pricing", "statusCode": 200 },
              "json": null
            }
          ],
          "errors": [],
          "expires_at": "2026-10-27T12:00:00Z"
        }
        On failure, an error string with recovery hints (see server instructions).
    """
    client = None
    try:
        client = _get_client(api_key, base_url)

        options = _build_crawl_options(
            limit, max_discovery_depth, include_paths, exclude_paths,
            allow_subdomains, allow_external_links, crawl_entire_domain,
            ignore_query_params, sitemap, delay, max_concurrency,
            scrape_formats, use_proxy, proxy, cookie,
        )

        kwargs: dict[str, Any] = {}
        if poll_interval is not None:
            kwargs["poll_interval"] = poll_interval
        if timeout is not None:
            kwargs["timeout"] = timeout

        if options:
            job = client.crawl(url, **kwargs, **options)
        else:
            job = client.crawl(url, **kwargs)

        # 大结果防护（≤100KB 行为不变；过大时落盘或截断预览）
        payload = _plain(job)
        return json.dumps(
            _protect_crawl_payload(payload),
            ensure_ascii=False, indent=2, default=str,
        )
    except Exception as e:
        return _friendly_error(e, context="crawl")
    finally:
        # 本地 HTTP 客户端随调用结束释放，避免长驻 stdio 进程连接泄漏
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# MCP tool 3b: webpipe_crawl_start
# ---------------------------------------------------------------------------

@mcp.tool()
def webpipe_crawl_start(
    url: str,
    limit: Optional[int] = None,
    max_discovery_depth: Optional[int] = None,
    include_paths: Optional[list[str]] = None,
    exclude_paths: Optional[list[str]] = None,
    allow_subdomains: Optional[bool] = None,
    allow_external_links: Optional[bool] = None,
    crawl_entire_domain: Optional[bool] = None,
    ignore_query_params: Optional[bool] = None,
    sitemap: Optional[str] = None,
    delay: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    scrape_formats: Optional[list[str]] = None,
    use_proxy: Optional[bool] = None,
    proxy: Optional[str] = None,
    cookie: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Submit an async crawl job and return its id immediately (non-blocking).

    Same crawl options as webpipe_crawl, but returns right away with a job
    id instead of polling until completion. Fetch progress/results later
    with webpipe_crawl_status(job_id). Best for large/long crawls: the job
    keeps running server-side and results stay retrievable for 24 hours —
    a timeout or lost connection never costs a blind re-run.

    Args:
        url: Start URL (required).
        limit: Max pages to crawl. Default 100, max 10000.
        max_discovery_depth: URL discovery depth.
        include_paths: Regex array; only crawl matching paths.
        exclude_paths: Regex array; skip matching paths.
        allow_subdomains: Allow subdomains. Default false.
        allow_external_links: Allow external links. Default false.
        crawl_entire_domain: Crawl the entire domain.
        ignore_query_params: Ignore URL query parameters.
        sitemap: Sitemap strategy: include / skip / only.
        delay: Delay per request in milliseconds. Default 0.
        max_concurrency: Max concurrency 1-10. Default 3.
        scrape_formats: Formats scraped per page. Default ["markdown"].
        use_proxy: Enable the proxy pool.
        proxy: Custom proxy.
        cookie: Cookie string in header format.
        api_key: WebPipe API key.
        base_url: API base URL.

    Returns:
        JSON string, e.g.:
        {
          "id": "job-abc123",
          "url": "https://example.com",
          "next": "call webpipe_crawl_status(job_id=...) to fetch progress/results"
        }
        On failure, an error string with recovery hints (see server instructions).
    """
    client = None
    try:
        client = _get_client(api_key, base_url)
        options = _build_crawl_options(
            limit, max_discovery_depth, include_paths, exclude_paths,
            allow_subdomains, allow_external_links, crawl_entire_domain,
            ignore_query_params, sitemap, delay, max_concurrency,
            scrape_formats, use_proxy, proxy, cookie,
        )
        job = client.start_crawl(url, **options)
        payload = _plain(job)
        payload["next"] = (
            'call webpipe_crawl_status(job_id="' + payload.get("id", "") + '") '
            "to fetch progress and results (kept 24 hours)"
        )
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        return _friendly_error(e, context="crawl")
    finally:
        # 本地 HTTP 客户端随调用结束释放，避免长驻 stdio 进程连接泄漏
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# MCP tool 3c: webpipe_crawl_status
# ---------------------------------------------------------------------------

@mcp.tool()
def webpipe_crawl_status(
    job_id: str,
    include_data: bool = True,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Fetch the status and (partial or final) results of a crawl job by id.

    Pair with webpipe_crawl_start: submit without blocking, then fetch now
    or later. Results are kept for 24 hours after the job completes.

    Args:
        job_id: Crawl job id returned by webpipe_crawl_start.
        include_data: Include the scraped pages in the response. Pass false
            to check progress cheaply (status/total/completed/errors only).
        api_key: WebPipe API key.
        base_url: API base URL.

    Returns:
        JSON string, e.g.:
        {
          "status": "completed",
          "total": 12,
          "completed": 12,
          "data": [ ...documents... ],
          "errors": [],
          "expires_at": "2026-11-27T12:00:00Z"
        }
        "data" is omitted (with a hint) when include_data=false. On failure,
        an error string with recovery hints (see server instructions).
    """
    client = None
    try:
        client = _get_client(api_key, base_url)
        job = client.get_crawl_status(job_id)
        payload = _plain(job)
        if not include_data:
            payload.pop("data", None)
            payload["data_omitted"] = True
            payload["hint"] = "pass include_data=true to fetch the scraped pages"
        # include_data=true 的大结果同样走防护（include_data=false 无 data，不受影响）
        return json.dumps(
            _protect_crawl_payload(payload),
            ensure_ascii=False, indent=2, default=str,
        )
    except Exception as e:
        return _friendly_error(e, context="crawl")
    finally:
        # 本地 HTTP 客户端随调用结束释放，避免长驻 stdio 进程连接泄漏
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# MCP tool 4: webpipe_browser
# ---------------------------------------------------------------------------


def _parse_structured_cookies(cookie: str) -> Optional[list[dict[str, Any]]]:
    """识别结构化 Cookie 输入；返回 None 表示按 header 字符串处理（原路径不变）。

    支持三种 JSON 形态（均要求每项含 name/value，其余字段 domain/path/secure/
    httpOnly/sameSite 等原样透传给 SDK）：
      1. '[{"name": "...", "value": "...", "domain": "..."}, ...]'
      2. '{"cookies": [{"name": ...}, ...]}'（包装对象）
      3. '{"name": "...", "value": "..."}'（单个 Cookie，自动包成数组）
    以 '[' 或 '{' 开头但解析失败/结构非法时抛 ValueError 并给出可操作指引，
    绝不静默回退为 header 字符串——那只会换来更难懂的服务端报错。
    """
    s = (cookie or "").strip()
    if not s or s[0] not in "[{":
        return None
    try:
        data = json.loads(s)
    except ValueError as ve:
        raise ValueError(
            f"❌ cookie 参数以 '{s[0]}' 开头但不是合法 JSON：{ve}。"
            f"请传 header 字符串（'name=val; name2=val2'）或 JSON 数组 "
            f"'[{{\"name\": ..., \"value\": ...}}]'"
        )
    if isinstance(data, dict) and isinstance(data.get("cookies"), list):
        data = data["cookies"]
    elif isinstance(data, dict) and data.get("name"):
        data = [data]
    if not isinstance(data, list):
        raise ValueError(
            "❌ cookie JSON 须为数组 [{name, value, ...}]、"
            '{"cookies": [...]} 或单个 {name, value} 对象'
        )
    normalized: list[dict[str, Any]] = []
    for i, c in enumerate(data):
        if not isinstance(c, dict) or not c.get("name") or "value" not in c:
            raise ValueError(
                f"❌ cookie[{i}] 缺少 name/value 字段：每项须为 "
                '{"name": ..., "value": ...}（domain/path/secure 等可选）'
            )
        item = dict(c)
        item["name"] = str(item["name"])
        item["value"] = str(item["value"])
        normalized.append(item)
    return normalized


@mcp.tool()
def webpipe_browser(
    url: Optional[str] = None,
    session_id: Optional[str] = None,
    actions: Optional[list[dict[str, Any]]] = None,
    navigate_url: Optional[str] = None,
    formats: Optional[list[str]] = None,
    scroll_to_bottom: Optional[bool] = None,
    max_scrolls: Optional[int] = None,
    scroll_wait: Optional[int] = None,
    scroll_step: Optional[int] = None,
    cookie: Optional[str] = None,
    cookie_action: Optional[str] = None,
    proxy: Optional[str] = None,
    session_name: Optional[str] = None,
    ttl: Optional[int] = None,
    auto_close: Optional[bool] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Persistent headless browser — create a session, run interactions, scrape the page.

    Use when the page needs JavaScript to render, or requires interaction:
    login, clicking, filling forms, dropdowns, screenshots, infinite scroll.

    HOW TO USE (three patterns):

    Pattern A — one-shot (most common). Omit session_id: a session is created
    at `url`, all `actions` run in order, the page is scraped, and the session
    closes automatically. When calling with `actions`, pass `formats`
    explicitly if you also want the page content — action-only calls skip the
    final scrape (it would be an extra billed call you did not ask for).
        webpipe_browser(url="https://example.com",
                        actions=[{"type": "click", "selector": "#more"},
                                 {"type": "wait", "ms": 500}],
                        formats=["markdown"])

    Pattern B — persistent session. Set auto_close=false: the session stays
    open and the response contains its session_id. Pass that session_id on
    the next call to continue operating on the SAME browser (state, cookies
    and login survive across calls). Follow-up calls that pass session_id
    keep the session open by default; pass auto_close=true explicitly when
    you are done with it.
        # Call 1: open and keep alive
        webpipe_browser(url="https://app.example.com/login", auto_close=false,
                        actions=[{"type": "fill", "selector": "#user", "value": "me"},
                                 {"type": "fill", "selector": "#pass", "value": "***"},
                                 {"type": "click", "selector": "button[type=submit]"},
                                 {"type": "wait_for", "selector": ".dashboard"}])
        # Call 2: reuse the session_id from call 1's response
        webpipe_browser(session_id="<session_id from call 1>",
                        navigate_url="https://app.example.com/settings")

    Pattern C — reusable login state. Pass session_name together with
    auto_close=false: the session state is saved under that name so a later
    call can restore the logged-in browser without redoing the login.

    CONSTRAINTS (server-side, read before multi-step plans):
    - A session auto-destroys after 5 minutes of INACTIVITY (status becomes
      "expired"). Space interactions accordingly; nothing survives an idle
      gap longer than 5 minutes.
    - Total session lifetime is 600s by default; pass ttl (600-3600 seconds)
      for long interactive tasks — a multi-step plan longer than 10 minutes
      will otherwise be cut off mid-work even if actively used.
    - Concurrent running-session limits depend on the account plan (free
      tier: 2). If creation fails with a plan-limit error (3001/429), close
      sessions you no longer need (explicit auto_close=true on a session_id
      call) and retry — do not blindly re-create.
    - Session creation is rate-limited; space repeated creations ~60s apart.

    TIPS:
    - After click/fill that triggers loading, add {"type": "wait_for",
      "selector": "..."} or {"type": "wait", "ms": 800} before scraping.
    - Infinite-scroll pages: set scroll_to_bottom=true (optionally max_scrolls,
      scroll_wait, scroll_step) and the page is scrolled before the final scrape.
    - screenshots return per-step results inside "steps"; the final page
      content is under "final_page" (or inside the navigate step result).
      Screenshots are always written as PNG files (default: the artifacts/
      directory next to server.py; set the WEBPIPE_ARTIFACT_DIR env var to
      customize the path) — the result carries only the file path, so the
      agent context stays clean.
    - actions run sequentially; a failing action records {"error": ...} for
      that step and the remaining actions still run.

    Args:
        url: Start URL used when creating the session (ignored if session_id is given).
        session_id: Existing session ID; skips creation and operates on that session.
        actions: Interaction list executed in order. Each item is like
            {"type": "click", "selector": "..."}; supported types:
            click(selector, wait_after?), fill(selector, value),
            select(selector, value), press(key, selector?, wait_after?),
            scroll(direction?, amount?), wait(ms), wait_for(selector, timeout?),
            hover(selector), check(selector), screenshot(full_page?),
            evaluate(expression). Screenshots are always saved as PNG files
            (default: artifacts/ next to server.py; WEBPIPE_ARTIFACT_DIR env
            overrides the path) — the result carries only the file path.
        navigate_url: Navigate to this URL and scrape it (runs a navigate step).
        formats: Output formats of the final scrape. Default ["markdown"];
            pass it explicitly when calling with `actions` or reusing a
            session to also get the page content (otherwise the final
            scrape is skipped).
        scroll_to_bottom: Scroll to the bottom before scraping.
        max_scrolls: Max scroll rounds (<= 30).
        scroll_wait: Wait in milliseconds after each scroll.
        scroll_step: Pixels per scroll.
        cookie: Cookie for the session, in one of two forms:
            1) header string ("name=val; name2=val2") — injected at session
               creation;
            2) structured JSON — an array of cookie objects
               ('[{"name": ..., "value": ..., "domain": ...}]'; a single
               cookie object or {"cookies": [...]} also accepted). This form
               is injected after the session starts via the structured
               cookies API, bypassing the create-time limitation where
               "__Secure-" prefixed cookie names fail with a 500. It also
               works together with session_id to add cookies to an existing
               session (a plain header string is ignored in that case).
        cookie_action: Cookie management mode. Default None: cookies are
            injected (when `cookie` is given) and the page actions run as
            usual. "get": read all session cookies and return them as JSON
            (`cookies` array) — no actions/scrape run. "clear": remove all
            session cookies (`cookies_cleared: true`) — no actions/scrape
            run; inject again with a subsequent call. Works with both new
            sessions and session_id reuse; pairs with auto_close for
            one-shot checks.
        proxy: Custom proxy used when creating the session.
        session_name: Persistence name for saving/reusing a logged-in session.
        ttl: Total session lifetime in seconds (600-3600). Default 600 (10
            minutes) — pass a larger value for interactive tasks that run
            longer than 10 minutes. Ignored when session_id is given.
            Applies only to newly created sessions; idle-destroy after
            5 minutes of inactivity still applies regardless of ttl.
        auto_close: Close the session when done. Default: true for newly
            created sessions; false when reusing an existing session_id
            (persistent sessions are not closed by accident). Set it
            explicitly to override either default.
        api_key: WebPipe API key.
        base_url: API base URL.

    Returns:
        JSON string, e.g.:
        {
          "session_id": "bs-3f8a2c",
          "steps": [
            { "index": 0, "type": "fill", "result": { "ok": true } },
            { "index": 1, "type": "click", "result": { "ok": true } }
          ],
          "final_page": {
            "markdown": "# Dashboard\\n\\n...",
            "html": null,
            "rawHtml": null,
            "links": null,
            "metadata": { "title": "Dashboard", "sourceURL": "https://app.example.com/", "statusCode": 200 },
            "json": null
          },
          "closed": true
        }
        "final_page" appears when the page was scraped without navigate_url;
        navigate results are nested under "steps". "closed" is false when the
        session is kept open (auto_close=false, or session_id reuse without
        an explicit auto_close). On failure, an error string with recovery
        hints (see server instructions).
    """
    # 会话句柄提到 try 外，finally 中按 auto_close 决策关闭（1：异常路径不泄漏并发名额）
    session = None
    # 复用既有会话（session_id）时默认保持打开，避免误关要复用的持久会话；
    # 新建会话场景默认用完即关，防止并发名额泄漏。显式传值始终优先。
    if auto_close is None:
        auto_close = not session_id
    result: dict[str, Any] = {"session_id": None, "steps": []}
    error_text: Optional[str] = None
    cookie_mgmt_done = False  # get/clear 模式下跳过后续业务段
    client = None
    try:
        client = _get_client(api_key, base_url)
        # 记录用户是否显式要求页面内容（传 formats 或滚动参数）。
        # actions / 会话复用场景不再默认追加最终 scrape，避免无感计费；
        # 纯抓取用途（无 actions 且无 session_id）保持默认 markdown 抓取。
        wants_content = formats is not None or bool(scroll_to_bottom) or bool(max_scrolls)
        formats = formats or ["markdown"]

        # --- Cookie 入参识别（5：结构化 JSON 走 set_cookies 两段式，绕开
        #     cookie_action="get"/"clear" 时改为读取/清空会话 cookie）---
        structured_cookies = (
            _parse_structured_cookies(cookie) if cookie is not None else None
        )
        if cookie_action not in (None, "get", "clear"):
            raise ValueError(
                f"❌ cookie_action 仅支持 'get' / 'clear'，收到：{cookie_action!r}"
            )

        # --- Get / create session ---
        if session_id:
            session = _session_by_id(client, session_id)
            # C9 修正（官方文档）：starting 会话放行——服务端对 starting
            # 会话的命令会自动等待就绪（最长 60s），报错反而拦截合法复用
            if getattr(session, "status", None) == "starting":
                result["warning"] = (
                    "会话正在启动（starting），命令将由服务端自动等待就绪后"
                    "执行（最长 60 秒）"
                )
        else:
            create_kwargs: dict[str, Any] = {}
            if url is not None:
                create_kwargs["url"] = url
            if cookie is not None and structured_cookies is None:
                create_kwargs["cookie"] = cookie  # header 字符串走原路径
            if proxy is not None:
                create_kwargs["proxy"] = proxy
            if session_name is not None:
                create_kwargs["session_name"] = session_name
            if ttl is not None:
                # ttl 透传（官方 API 支持 600-3600，SDK create() 未封装）：
                # 借用 SDK HTTP 层直连（Firecrawl MCP 对未封装端点的同款做法），
                # 认证/头/超时仍由 SDK HttpClient 负责；受 C11 版本门禁保护
                if not 600 <= int(ttl) <= 3600:
                    raise ValueError(
                        f"❌ ttl 超出服务端允许范围（600-3600 秒），收到：{ttl}"
                    )
                from webpipe.browser import BrowserSession
                from webpipe.types import SessionInfo
                body = dict(create_kwargs)
                body["ttl"] = int(ttl)
                info = SessionInfo.model_validate(
                    client._http.post("/api/v1/browser", body)
                )
                session = BrowserSession(client._http, info)
            else:
                session = client.browser.create(**create_kwargs)
            session.wait_until_running()

        # --- Structured cookie injection（新建与复用的会话均可注入）---
        if structured_cookies:
            session.set_cookies(structured_cookies)

        result["session_id"] = session.id
        if structured_cookies:
            result["cookies_injected"] = len(structured_cookies)

        # --- Cookie 读取 / 清空（6：补齐 SDK get_cookies/clear_cookies 能力）---
        if cookie_action == "get":
            cookies_got = session.get_cookies()
            result["cookies"] = [
                c.model_dump(exclude_none=True) if hasattr(c, "model_dump") else c
                for c in cookies_got
            ]
            cookie_mgmt_done = True
        if cookie_action == "clear":
            clear_result = session.clear_cookies()
            result["cookies_cleared"] = True
            result["clear_response"] = clear_result
            cookie_mgmt_done = True

        # cookie_action=get/clear 的分支已各自写入结果字段；
        # navigate/actions/scrape/save_session 由下方四个独立守卫按 cookie_mgmt_done 跳过。

        # --- Navigate ---
        if not cookie_mgmt_done and navigate_url:
            nav_kwargs: dict[str, Any] = {"url": navigate_url, "formats": formats}
            if scroll_to_bottom is not None:
                nav_kwargs["scroll_to_bottom"] = scroll_to_bottom
            if max_scrolls is not None:
                nav_kwargs["max_scrolls"] = max_scrolls
            if scroll_wait is not None:
                nav_kwargs["scroll_wait"] = scroll_wait
            if scroll_step is not None:
                nav_kwargs["scroll_step"] = scroll_step
            doc = session.navigate(**nav_kwargs)
            result["steps"].append({"action": "navigate", "url": navigate_url, "result": doc.model_dump()})

        # --- Run actions list ---
        if not cookie_mgmt_done and actions:
            for i, act in enumerate(actions):
                atype = act.get("type")
                if not atype:
                    result["steps"].append({"index": i, "error": "missing `type` field"})
                    continue
                params = {k: v for k, v in act.items() if k != "type" and v is not None}
                try:
                    r = _dispatch_action(session, atype, params)
                    result["steps"].append({"index": i, "type": atype, "result": r})
                except Exception as ae:
                    result["steps"].append({"index": i, "type": atype, "error": str(ae)})

        # --- Final scrape (only when content is actually requested; see C4) ---
        if not cookie_mgmt_done and not navigate_url and (wants_content or (not actions and not session_id)):
            scrape_kwargs: dict[str, Any] = {"formats": formats}
            if scroll_to_bottom is not None:
                scrape_kwargs["scroll_to_bottom"] = scroll_to_bottom
            if max_scrolls is not None:
                scrape_kwargs["max_scrolls"] = max_scrolls
            if scroll_wait is not None:
                scrape_kwargs["scroll_wait"] = scroll_wait
            if scroll_step is not None:
                scrape_kwargs["scroll_step"] = scroll_step
            doc = session.scrape(**scrape_kwargs)
            result["final_page"] = doc.model_dump()

        # --- Persist login state ---
        if not cookie_mgmt_done and session_name is not None:
            try:
                save_r = session.save_session()
                result["save_session"] = save_r
            except Exception:
                pass

    except Exception as e:
        error_text = _friendly_error(e, context="browser")
    finally:
        # 无论正常返回还是异常，auto_close=true 且会话存在时都必须关闭，
        # 避免占用服务端每用户 2 个 running 会话的配额；关闭失败只记录，不掩盖原始错误。
        if auto_close and session is not None:
            try:
                session.close()
                result["closed"] = True
            except Exception:
                result["closed"] = False
        elif session is not None:
            # cookie_action=get/clear 的早返回路径也如实报告会话保持打开
            result["closed"] = False
        # 本地 HTTP 客户端随调用结束释放（会话状态在服务端，不影响持久会话复用）；
        # 必须在 session.close() 之后执行，会话关闭请求依赖该客户端。
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    # 关闭动作发生在序列化之前，保证返回 JSON 的 closed 字段真实反映会话状态
    if error_text is not None:
        return error_text
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)


def _handle_screenshot_result(shot: Any, full_page: bool) -> Any:
    """处理 screenshot 返回值，保护 Agent context（C30：默认落盘）。

    - base64 PNG 解码落盘（screenshot_<时间戳>.png，目录不存在自动创建），
      返回 {"saved_to", "bytes", "full_page"}——context 里只剩路径。
      目录默认 server 目录 artifacts/，env WEBPIPE_ARTIFACT_DIR 可自定义。
    - 落盘失败回退为返回 base64 + warning（不吞错、不假装截图存在），
      warning 提示检查目录可写性。
    """

    def _find_b64(obj: Any) -> Optional[str]:
        """在返回 dict 的常见字段中定位 base64 图片数据。"""
        if isinstance(obj, str) and len(obj) > 256:
            return obj
        if isinstance(obj, dict):
            for key in ("image", "png", "data", "base64", "screenshot", "content"):
                v = obj.get(key)
                if isinstance(v, str) and len(v) > 256:
                    return v
            for v in obj.values():
                found = _find_b64(v)
                if found:
                    return found
        if isinstance(obj, list):
            for v in obj:
                found = _find_b64(v)
                if found:
                    return found
        return None

    b64 = _find_b64(shot)
    if b64 is None:
        return shot  # 结构不符合预期，原样返回（不猜测）

    artifact_dir = _artifact_dir()
    if artifact_dir:
        try:
            os.makedirs(artifact_dir, exist_ok=True)
            fname = "screenshot_{}.png".format(datetime.now().strftime("%Y%m%d_%H%M%S"))
            path = os.path.join(artifact_dir, fname)
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
            return {
                "saved_to": os.path.abspath(path),
                "bytes": len(base64.b64decode(b64)),
                "full_page": full_page,
            }
        except Exception as se:
            return {
                **(shot if isinstance(shot, dict) else {"data": shot}),
                "warning": (
                    f"截图落盘失败（{type(se).__name__}: {se}），"
                    f"结果以 base64 形式返回；请检查 artifacts 目录可写性"
                    f"（env WEBPIPE_ARTIFACT_DIR 可自定义路径）"
                ),
            }

    # 理论上不可达（_artifact_dir 恒返回非空路径）；防御性兜底：原样返回
    return shot


def _dispatch_action(session, atype: str, params: dict[str, Any]) -> Any:
    """Dispatch an action dict to the matching SDK method. Strictly aligned with BrowserSession source."""
    if atype == "click":
        return session.click(params["selector"], wait_after=params.get("wait_after"))
    if atype == "fill":
        return session.fill(params["selector"], params["value"])
    if atype == "select":
        return session.select(params["selector"], params["value"])
    if atype == "press":
        return session.press(
            params["key"],
            selector=params.get("selector"),
            wait_after=params.get("wait_after"),
        )
    if atype == "scroll":
        return session.scroll(
            direction=params.get("direction", "down"),
            amount=params.get("amount"),
        )
    if atype == "wait":
        return session.wait(ms=params.get("ms", 1000))
    if atype == "wait_for":
        return session.wait_for(params["selector"], timeout=params.get("timeout"))
    if atype == "hover":
        return session.hover(params["selector"])
    if atype == "check":
        return session.check(params["selector"])
    if atype == "screenshot":
        shot = session.screenshot(full_page=params.get("full_page", False))
        return _handle_screenshot_result(shot, full_page=bool(params.get("full_page", False)))
    if atype == "evaluate":
        # Accept both the canonical `expression` and the legacy `script` key
        expression = params.get("expression") or params.get("script")
        if not expression:
            raise ValueError(
                "evaluate action requires an `expression` parameter "
                "(a JavaScript string to run in the page)"
            )
        return session.evaluate(expression)
    # Unknown type -> fall back to the generic action passthrough
    return session.action(atype, **params)


def _session_by_id(client: WebpipeClient, session_id: str):
    """Restore a BrowserSession by session_id.

    webpipe-sdk 0.1.2 exposes no public "get session" API, so this mirrors
    what BrowserResource.create() does internally with the same constructor.
    Pinned to SDK 0.1.x: if the SDK internals change, fail with a clear
    message instead of an obscure AttributeError.

    Validate the session status BEFORE handing out the handle — server
    destroys sessions after 5 minutes idle, so reusing a dead session_id
    must fail with actionable guidance instead of an obscure node error.
    Starting is allowed (verified against official docs): commands sent to
    a starting session are auto-waited by the server (up to 60s), so an
    error here would wrongly block legitimate reuse.
    """
    from webpipe.browser import BrowserSession
    from webpipe.types import SessionInfo

    try:
        info_dict = client._http.get(f"/api/v1/browser/{session_id}")
        from pydantic import ValidationError
        try:
            info = SessionInfo.model_validate(info_dict)
        except ValidationError as ve:
            # 未知状态等非法字段会被 pydantic literal 校验拦截，转明确指引
            raise ValueError(
                f"❌ 会话 {session_id} 的状态信息无法解析（SDK/服务端版本可能"
                f"不匹配）。请新建会话，或安装兼容版 SDK 后重试。"
            ) from ve
    except AttributeError:
        raise RuntimeError(
            "Cannot restore this browser session: the installed webpipe-sdk "
            "version changed its internal API. Re-create the session with "
            "webpipe_browser(url=...) instead of passing session_id."
        )
    status = getattr(info, "status", None)
    if status == "starting":
        # C9 修正：官方文档——命令发出时若会话仍在 starting，服务端自动等待
        # 就绪后执行（最长 60 秒）。放行比报错更符合服务端语义。
        return BrowserSession(client._http, info)
    if status != "running":
        expires_at = getattr(info, "expires_at", None)
        expires_note = f"（到期时间：{expires_at}）" if expires_at else ""
        if status == "expired":
            hint = (
                f"❌ 会话 {session_id} 已过期（状态：expired）{expires_note}。"
                "浏览器会话空闲 5 分钟即销毁，总寿命默认 600 秒（ttl 上限 3600）。"
                "请新建会话；如需保留登录态，创建时传 session_name 保存，"
                "之后按名字恢复。"
            )
        elif status in ("stopped", "error"):
            hint = (
                f"❌ 会话 {session_id} 不可用（状态：{status}）{expires_note}。"
                "stopped 通常表示会话已被关闭。请新建会话；如需保留登录态，"
                "创建时传 session_name 保存，之后按名字恢复。"
            )
        else:  # 未知状态：防御性报错
            hint = (
                f"❌ 会话 {session_id} 状态异常（状态：{status}）{expires_note}。"
                "请新建会话或稍后重试。"
            )
        raise ValueError(hint)
    return BrowserSession(client._http, info)


# ---------------------------------------------------------------------------
# SDK version gate (C11)
# ---------------------------------------------------------------------------

# server.py 依赖 SDK 内部结构（client._http、BrowserSession 构造签名等），
# 上游 minor 升级可能无声破坏这些内部 API。启动时 fail-fast：不在兼容范围内
# 直接给出可操作错误，替代"跑到一半 AttributeError"。
_SDK_COMPAT_RANGE = "0.1.x"


def _check_sdk_version() -> None:
    try:
        from webpipe import __version__ as sdk_version
    except ImportError:
        # stderr：stdio 模式下 stdout 是 JSON-RPC 协议通道，诊断信息必须走 stderr
        print(
            "❌ webpipe-sdk is not installed. Run: pip install "
            f"'webpipe-sdk>={_SDK_COMPAT_RANGE.rstrip('.x')}'",
            file=sys.stderr,
        )
        raise SystemExit(1)
    major_minor = ".".join((sdk_version or "0.0.0").split(".")[:2])
    if not major_minor.startswith("0.1"):
        print(
            f"❌ webpipe-sdk {sdk_version} is out of the tested compatibility "
            f"range ({_SDK_COMPAT_RANGE}). This server relies on SDK internals "
            f"(client._http, BrowserSession signatures) that may have changed. "
            f"Install a compatible version: pip install 'webpipe-sdk>=0.1.2,<0.2'. "
            f"If you intentionally upgraded, review _session_by_id and re-test "
            f"before raising the gate.",
            file=sys.stderr,
        )
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Default stdio mode for local debugging
    _check_sdk_version()
    mcp.run(transport="stdio")
