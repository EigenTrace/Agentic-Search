"""Web scraper: httpx + trafilatura, with optional Playwright fallback for JS pages."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from html import unescape
from typing import TYPE_CHECKING, Optional
from urllib import robotparser
from urllib.parse import urlparse

import httpx
import trafilatura

from config import SCRAPE_CONCURRENCY, USER_AGENT
from models.schema import ScrapedPage
from utils.cache import CacheDB
from utils.llm import CostTracker
from utils.safe_fetch import fetch, safe_client

if TYPE_CHECKING:
    from playwright.async_api import Page, Response, Route

logger = logging.getLogger(__name__)

THIN_CONTENT_THRESHOLD = 200
BROWSER_SECONDS = 40.0
NO_NETWORK = "http://127.0.0.1:9"  # nothing listens here


async def scrape_urls(
    urls: list[str],
    cost: CostTracker,
    cache: CacheDB | None = None,
    *,
    use_playwright_fallback: bool = True,
) -> list[ScrapedPage]:
    """Scrape every URL concurrently. Cached pages bypass the network."""
    semaphore = asyncio.Semaphore(SCRAPE_CONCURRENCY)
    robots_cache: dict[str, robotparser.RobotFileParser | None] = {}

    async with safe_client(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    ) as client:
        tasks = [
            _scrape_one(
                url,
                client,
                semaphore,
                cache,
                robots_cache,
                use_playwright_fallback=use_playwright_fallback,
            )
            for url in urls
        ]
        results = await asyncio.gather(*tasks, return_exceptions=False)

    pages = [r for r in results if r is not None and r.content]
    cost.pages_scraped += len(pages)
    return pages


async def _scrape_one(
    url: str,
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    cache: CacheDB | None,
    robots_cache: dict[str, robotparser.RobotFileParser | None],
    *,
    use_playwright_fallback: bool,
) -> Optional[ScrapedPage]:
    if cache is not None:
        cached = await cache.get_page(url)
        if cached is not None:
            logger.info("scrape cache: %s [%s]", url, "hit" if cached.content else "neg")
            return cached if cached.content else None

    if not await _robots_allows(url, client, robots_cache):
        logger.info("robots.txt disallows %s", url)
        if cache is not None:
            await cache.set_page(
                url,
                ScrapedPage(
                    url=url, title="", content="", scraped_at=_now_iso(),
                    method="robots_blocked", content_length=0,
                ),
                status="failed",
            )
        return None

    async with semaphore:
        page = await _fetch_with_httpx(url, client)
        if (page is None or len(page.content) < THIN_CONTENT_THRESHOLD) and use_playwright_fallback:
            pw_page = await _fetch_with_playwright(url, client)
            if pw_page is not None and len(pw_page.content) >= THIN_CONTENT_THRESHOLD:
                page = pw_page

    if page is None or not page.content:
        if cache is not None:
            await cache.set_page(
                url,
                ScrapedPage(
                    url=url, title="", content="", scraped_at=_now_iso(),
                    method="failed", content_length=0,
                ),
                status="failed",
            )
        return None

    if cache is not None:
        await cache.set_page(url, page, status="success")
    return page


async def _fetch_with_httpx(url: str, client: httpx.AsyncClient) -> Optional[ScrapedPage]:
    try:
        resp = await fetch(client, url)
    except Exception as e:  # noqa: BLE001
        logger.info("httpx fetch failed %s: %s", url, e)
        return None
    if resp.status_code >= 400:
        logger.info("HTTP %s for %s", resp.status_code, url)
        return None
    content_type = resp.headers.get("content-type", "")
    if "html" not in content_type and "text" not in content_type:
        return None
    extracted = _extract_text(resp.text, url)
    return ScrapedPage(
        url=url,
        title=_extract_title(resp.text),
        content=extracted,
        scraped_at=_now_iso(),
        method="httpx",
        content_length=len(extracted),
    )


async def _fetch_with_playwright(url: str, client: httpx.AsyncClient) -> Optional[ScrapedPage]:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.info("Playwright not installed; skipping JS fallback for %s", url)
        return None
    try:
        async with asyncio.timeout(BROWSER_SECONDS), async_playwright() as p:
            # Scripts can open any address, so the browser gets no network of its own.
            # _answer fetches what it asks for, and everything else goes to a dead proxy.
            browser = await p.chromium.launch(
                headless=True,
                proxy={"server": NO_NETWORK, "bypass": "<-loopback>"},
                args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            )
            ctx = await browser.new_context(user_agent=USER_AGENT, service_workers="block")
            await ctx.route("**/*", lambda route: _answer(route, client))
            try:
                page = await ctx.new_page()
                statuses: list[int] = []  # of the pages it opened, the last one is still open
                page.on("response", lambda r: _note_status(r, page, statuses))
                await page.goto(url, wait_until="networkidle", timeout=20000)
                if not statuses or statuses[-1] >= 400:
                    # An error page, or a page that asks whether the visitor is a robot
                    logger.info("browser got HTTP %s for %s", statuses, url)
                    return None
                html = await page.content()
                title = await page.title()
            finally:
                await ctx.unroute_all(behavior="ignoreErrors")
                await browser.close()
    except Exception as e:  # noqa: BLE001
        logger.info("Playwright failed %s: %s", url, e)
        return None
    extracted = _extract_text(html, url)
    return ScrapedPage(
        url=url,
        title=title or "",
        content=extracted,
        scraped_at=_now_iso(),
        method="playwright",
        content_length=len(extracted),
    )


def _note_status(response: Response, page: Page, statuses: list[int]) -> None:
    if response.request.is_navigation_request() and response.frame == page.main_frame:
        statuses.append(response.status)


async def _answer(route: Route, client: httpx.AsyncClient) -> None:
    """Answer one request of the browser with a page from the checked client."""
    request = route.request
    if request.resource_type in ("image", "media", "font"):
        await route.abort()  # not needed to read the text
        return
    try:
        resp = await fetch(
            client,
            request.url,
            method=request.method,
            headers=request.headers,
            body=request.post_data_buffer,
        )
    except Exception as e:  # noqa: BLE001
        logger.info("browser request failed %s: %s", request.url, e)
        await route.abort()
        return
    if request.is_navigation_request() and resp.url != httpx.URL(request.url):
        # After a redirect, let the browser open the new address itself. Otherwise the page's
        # relative links would start from the old one.
        target = json.dumps(str(resp.url)).replace("<", "\\u003c")
        await route.fulfill(
            content_type="text/html", body=f"<script>location.replace({target})</script>"
        )
        return
    await route.fulfill(status=resp.status_code, headers=dict(resp.headers), body=resp.content)


async def _robots_allows(
    url: str,
    client: httpx.AsyncClient,
    cache: dict[str, robotparser.RobotFileParser | None],
) -> bool:
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    if base not in cache:
        rp = robotparser.RobotFileParser()
        try:
            resp = await fetch(client, f"{base}/robots.txt", seconds=8.0)
            if resp.status_code < 400 and resp.text:
                rp.parse(resp.text.splitlines())
            else:
                rp = None  # No robots.txt; treat as allowed
        except Exception:  # noqa: BLE001
            rp = None
        cache[base] = rp
    rp = cache[base]
    if rp is None:
        return True
    try:
        return rp.can_fetch(USER_AGENT, url)
    except Exception:  # noqa: BLE001
        return True


# "<b>Stars</b><b>4.5k</b>" has no space, but a visitor sees two words.
_TAGS_THAT_TOUCH = re.compile(r"(</[\w-]+>)(?=<\w)")


def _extract_text(html: str, url: str) -> str:
    try:
        text = trafilatura.extract(
            _TAGS_THAT_TOUCH.sub(r"\1 ", html),
            include_tables=True,
            include_links=False,
            include_comments=False,
            favor_recall=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.info("trafilatura failed %s: %s", url, e)
        return ""
    return (text or "").strip()


_TITLE_START = re.compile(r"<title", re.IGNORECASE)
_TITLE_END = re.compile(r"</title>", re.IGNORECASE)


def _extract_title(html: str) -> str:
    # Three plain searches. One pattern for all of it can take minutes on a hostile page.
    tag = _TITLE_START.search(html)
    start = html.find(">", tag.end()) + 1 if tag else 0
    end = _TITLE_END.search(html, start) if start else None
    if end is None:
        return ""
    return " ".join(unescape(html[start : end.start()]).split())[:200]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
