"""Optional Playwright browser adapter for JS-rendered company pages.

Off by default and requires the optional `playwright` dependency. Enforces robots.txt,
host block-lists, and private-network SSRF protection before navigation and on sub-requests.
"""

import logging
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import ParserError
from ..http import HttpClient, ensure_public_host, is_blocked_host
from ..normalize import canonicalize_url, utc_datetime
from .common import extract_page, make_document

log = logging.getLogger(__name__)
MIN_PAGE_CHARS = 300
NAVIGATION_TIMEOUT_MS = 15_000
_IDLE_WAIT_MS = 3_000


class PlaywrightAdapter:
    """Render key company URLs in headless Chromium when static HTML extraction is insufficient."""

    id = "playwright"
    source_type = "website"
    requires_env = None
    rate_limit = RateLimit(requests=1, per_seconds=2, scope="host")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            log.warning("playwright is not installed; install leadradar-parser[browser]")
            return

        targets = await _allowed_targets(company, plan, http)
        if not targets:
            return

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
            try:
                context = await browser.new_context(user_agent=http.settings.user_agent)
                settings = http.settings

                async def guard(route, request) -> None:  # type: ignore[no-untyped-def]
                    await _abort_blocked_hosts(route, request, settings)

                await context.route("**/*", guard)
                page = await context.new_page()
                for url in targets:
                    document = await _render_page(page, url, self.id)
                    if document is not None:
                        yield document
            finally:
                await browser.close()


async def _allowed_targets(
    company: ResolvedCompany,
    plan: CollectPlan,
    http: HttpClient,
) -> list[str]:
    targets: list[str] = []
    seen_canonical: set[str] = set()
    for url in (company.homepage_url, company.newsroom_url, company.careers_url):
        if not url:
            continue
        canonical = canonicalize_url(url)
        if canonical in seen_canonical:
            continue
        try:
            if await http.allowed(url):
                seen_canonical.add(canonical)
                targets.append(url)
        except ParserError:
            continue
    return targets[: plan.max_website_pages]


async def _render_page(page, url: str, adapter_id: str) -> Document | None:  # type: ignore[no-untyped-def]
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
        if response is None or response.status >= 400:
            return None
        try:
            await page.wait_for_load_state("networkidle", timeout=_IDLE_WAIT_MS)
        except Exception:
            # Pages with long-polling never settle to networkidle; DOM content is sufficient.
            pass
        final_url = page.url
        extracted = await extract_page(await page.content(), final_url)
    except Exception as exc:
        log.debug("playwright page failed: %s: %s", url, exc)
        return None

    if extracted is None or len(extracted.text) < MIN_PAGE_CHARS:
        return None

    return make_document(
        source_type="website",
        source_name=adapter_id,
        url=final_url,
        title=extracted.title or await page.title(),
        text=extracted.text,
        published_at=utc_datetime(extracted.date),
        meta={
            "page_kind": "other",
            "rendered_by": "playwright",
            "host": urlsplit(final_url).hostname,
        },
    )


async def _abort_blocked_hosts(route, request, settings) -> None:  # type: ignore[no-untyped-def]
    parts = urlsplit(request.url)
    if parts.scheme in {"data", "blob", "about"}:
        await route.continue_()
        return

    host = parts.hostname or ""
    if is_blocked_host(host):
        await route.abort()
        return

    try:
        await ensure_public_host(host, settings)
    except ParserError:
        await route.abort()
        return

    await route.continue_()
