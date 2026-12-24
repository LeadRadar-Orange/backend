"""Company website crawler driven by sitemaps, homepage navigation, and newsroom listings."""

import re
import zlib
from collections import deque
from collections.abc import AsyncIterator, Iterable
from contextlib import aclosing
from datetime import datetime
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

from lxml import etree, html

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import ParserError
from ..http import HttpClient
from ..normalize import canonicalize_url, utc_datetime
from ..taxonomy import load_data
from .common import extract_page, is_html, make_document

MAX_SITEMAPS = 5
MAX_SITEMAP_URLS = 5_000
MAX_SITEMAP_BYTES = 50_000_000
MAX_ARTICLES = 15
MIN_PAGE_CHARS = 300
LOCALE_SEGMENT = re.compile(r"^(?:[a-z]{2}|global)(?:[-_][a-z]{2})?$")
KIND_ORDER = ("news", "strategy", "ir", "about", "careers", "other")
ASSET_SUFFIXES = (
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".json",
    ".xml",
    ".zip",
    ".gz",
    ".mp3",
    ".mp4",
    ".mov",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
)


@lru_cache
def page_patterns() -> dict[str, tuple[str, ...]]:
    """Load URL path classification tokens from packaged taxonomy YAML."""
    data = load_data("url_patterns.yaml")
    if not isinstance(data, dict):
        raise ValueError("url_patterns.yaml must contain a mapping")
    return {str(kind): tuple(str(token).lower() for token in tokens) for kind, tokens in data.items()}


def page_kind(url: str) -> str:
    """Classify a company URL into a page category using path segments."""
    segments = _segments(url)
    for kind, tokens in page_patterns().items():
        for token in tokens:
            if len(token) <= 3 and token in segments:
                return kind
            if len(token) > 3 and any(token in segment for segment in segments):
                return kind
    return "other"


class WebsiteAdapter:
    """Collect balanced, deduplicated company web pages plus depth-1 newsroom articles."""

    id = "website"
    source_type = "website"
    requires_env = None
    rate_limit = RateLimit(requests=1, per_seconds=1, scope="host")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        roots = _site_roots(company)
        candidates = await self._candidate_urls(company, http, roots)
        newsroom = canonicalize_url(company.newsroom_url) if company.newsroom_url else None

        queue = deque(_select(candidates, plan, newsroom, company.domain))
        queued = set(queue)
        articles: deque[str] = deque()
        discovered_articles = 0

        max_documents = min(plan.max_website_pages, plan.max_items_per_source)
        max_fetches = plan.max_website_pages * 2
        emitted = 0
        fetches = 0

        while (articles or queue) and emitted < max_documents and fetches < max_fetches:
            is_article = bool(articles)
            url = articles.popleft() if is_article else queue.popleft()
            lastmod = candidates.get(url)
            if is_article and lastmod is not None and lastmod < plan.since:
                continue

            fetches += 1
            try:
                response = await http.get(url)
            except ParserError:
                continue

            final_url = str(response.url)
            if not is_html(response) or not _is_own(final_url, roots):
                continue

            kind = "news" if is_article else page_kind(url)
            if not is_article and kind == "news" and _is_listing(url, newsroom):
                discovered_articles = _enqueue_articles(
                    document=response.text,
                    final_url=final_url,
                    listing_url=url,
                    roots=roots,
                    queued=queued,
                    articles=articles,
                    current_count=discovered_articles,
                )

            extracted = await extract_page(response.text, final_url)
            if extracted is None or len(extracted.text) < MIN_PAGE_CHARS:
                continue

            published_at = utc_datetime(extracted.date) or lastmod
            if is_article and published_at is not None and published_at < plan.since:
                continue

            yield make_document(
                source_type="website",
                source_name=self.id,
                url=final_url,
                title=extracted.title or _html_title(response.text),
                text=extracted.text,
                published_at=published_at,
                meta={"page_kind": kind, "depth": int(is_article)},
            )
            emitted += 1

    async def _candidate_urls(
        self,
        company: ResolvedCompany,
        http: HttpClient,
        roots: set[str],
    ) -> dict[str, datetime | None]:
        homepage = company.homepage_url
        candidates: dict[str, datetime | None] = {canonicalize_url(homepage): None}
        if company.newsroom_url and _is_own(company.newsroom_url, roots):
            candidates[canonicalize_url(company.newsroom_url)] = None

        async with aclosing(sitemap_entries(company, http, roots)) as entries:
            async for location, lastmod in entries:
                if not _is_candidate(location, roots):
                    continue
                candidates[canonicalize_url(location)] = lastmod
                if len(candidates) >= MAX_SITEMAP_URLS:
                    break

        try:
            response = await http.get(homepage)
            base_url = str(response.url)
            for href in html.fromstring(response.text).xpath("//a[@href]/@href"):
                absolute = urljoin(base_url, str(href))
                if _is_candidate(absolute, roots):
                    candidates.setdefault(canonicalize_url(absolute), None)
        except (ParserError, etree.ParserError, ValueError):
            pass
        return candidates


async def sitemap_entries(
    company: ResolvedCompany,
    http: HttpClient,
    roots: set[str],
) -> AsyncIterator[tuple[str, datetime | None]]:
    """Yield `(loc, lastmod)` entries from robots.txt sitemaps or default sitemap paths."""
    sitemaps = await _discover_sitemaps(company, http, roots)
    queue = deque(sitemaps)
    visited: set[str] = set()
    emitted = 0

    while queue and len(visited) < MAX_SITEMAPS and emitted < MAX_SITEMAP_URLS:
        sitemap_url = queue.popleft()
        if sitemap_url in visited:
            continue
        visited.add(sitemap_url)

        try:
            response = await http.get(sitemap_url)
            root = _parse_xml(response.content)
        except (ParserError, etree.XMLSyntaxError, zlib.error):
            continue

        for node in root.xpath("//*[local-name()='url']"):
            locations = node.xpath("./*[local-name()='loc']/text()")
            location = str(locations[0]).strip() if locations else ""
            if urlsplit(location).scheme not in {"http", "https"} or not _is_own(location, roots):
                continue
            modified = node.xpath("./*[local-name()='lastmod']/text()")
            yield location, utc_datetime(str(modified[0]) if modified else None)
            emitted += 1
            if emitted >= MAX_SITEMAP_URLS:
                return

        for child in root.xpath("//*[local-name()='sitemap']/*[local-name()='loc']/text()"):
            queue.append(str(child).strip())


async def _discover_sitemaps(
    company: ResolvedCompany,
    http: HttpClient,
    roots: set[str],
) -> list[str]:
    homepage = company.homepage_url
    found: list[str] = []
    # Check primary domain first because homepages often geo-redirect to a regional site.
    for origin in dict.fromkeys((f"https://{company.domain}/", homepage)):
        try:
            found.extend(url for url in await http.robots_sitemaps(origin) if _is_own(url, roots))
        except ParserError:
            continue
    deduped = list(dict.fromkeys(found))
    if deduped:
        return deduped
    return [urljoin(homepage, "/sitemap.xml"), urljoin(homepage, "/sitemap_index.xml")]


def _enqueue_articles(
    *,
    document: str,
    final_url: str,
    listing_url: str,
    roots: set[str],
    queued: set[str],
    articles: deque[str],
    current_count: int,
) -> int:
    count = current_count
    for link in _article_links(document, final_url, listing_url, roots):
        if count >= MAX_ARTICLES:
            break
        if link not in queued:
            queued.add(link)
            articles.append(link)
            count += 1
    return count


def _select(
    candidates: dict[str, datetime | None],
    plan: CollectPlan,
    newsroom: str | None,
    domain: str = "",
) -> list[str]:
    """Select pages round-robin across page kinds, collapsing multi-locale duplicates."""
    buckets: dict[str, list[str]] = {kind: [] for kind in KIND_ORDER}
    for url in _one_per_locale(candidates, domain):
        buckets.setdefault(page_kind(url), []).append(url)

    def rank(url: str) -> tuple[int, int, float, int]:
        lastmod = candidates[url]
        is_fresh = int(lastmod is not None and lastmod >= plan.since)
        timestamp = lastmod.timestamp() if lastmod is not None else 0.0
        return (int(url == newsroom), is_fresh, timestamp, -len(_segments(url)))

    ordered_groups = [deque(sorted(buckets[kind], key=rank, reverse=True)) for kind in KIND_ORDER]
    selected: list[str] = []
    while len(selected) < plan.max_website_pages and any(ordered_groups):
        for group in ordered_groups:
            if group and len(selected) < plan.max_website_pages:
                selected.append(group.popleft())
    return selected


def _one_per_locale(candidates: dict[str, datetime | None], domain: str) -> list[str]:
    """Keep one localized copy per path, preferring primary domain and English/global variants."""

    def preference(url: str) -> tuple[int, int]:
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        locales = [segment for segment in _segments(url) if LOCALE_SEGMENT.match(segment)]
        is_english = all("en" in re.split(r"[-_]", locale) for locale in locales)
        domain_rank = 0 if host == domain or host.endswith(f".{domain}") else 1
        locale_rank = 0 if not locales else 1 if is_english else 2
        return (domain_rank, locale_rank)

    chosen: dict[str, str] = {}
    for url in sorted(candidates, key=preference):
        parts = urlsplit(url)
        locale_free_path = "/".join(
            segment for segment in _segments(url) if not LOCALE_SEGMENT.match(segment)
        )
        chosen.setdefault(f"{parts.query}|{locale_free_path}", url)

    kept = set(chosen.values())
    return [url for url in candidates if url in kept]


def _article_links(document: str, base: str, listing_url: str, roots: set[str]) -> Iterable[str]:
    listing_path = urlsplit(canonicalize_url(listing_url)).path
    listing_depth = len(_segments(listing_url))
    try:
        hrefs = html.fromstring(document).xpath("//a[@href]/@href")
    except (etree.ParserError, ValueError):
        return

    for href in hrefs:
        link = canonicalize_url(urljoin(base, str(href)))
        if not _is_candidate(link, roots) or "page=" in urlsplit(link).query:
            continue
        path = urlsplit(link).path
        below_listing = bool(listing_path) and path.startswith(f"{listing_path}/")
        if len(_segments(link)) > listing_depth and (below_listing or page_kind(link) == "news"):
            yield link


def _is_listing(url: str, newsroom: str | None) -> bool:
    return url == newsroom or len(_segments(url)) <= 2


def _site_roots(company: ResolvedCompany) -> set[str]:
    ats_host = company.ats.host.lower() if company.ats and company.ats.host else None
    roots = {company.domain, *company.own_domains}
    return {root.lower().removeprefix("www.") for root in roots if root and root.lower() != ats_host}


def _is_own(url: str, roots: set[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return any(host == root or host.endswith(f".{root}") for root in roots)


def _is_candidate(url: str, roots: set[str]) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme in {"http", "https"}
        and _is_own(url, roots)
        and not parts.path.lower().endswith(ASSET_SUFFIXES)
    )


def _segments(url: str) -> list[str]:
    return [segment for segment in urlsplit(url).path.lower().split("/") if segment]


def _parse_xml(content: bytes) -> etree._Element:
    if content[:2] == b"\x1f\x8b":
        # Some servers return raw gzipped sitemaps without setting Content-Encoding.
        content = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(content, MAX_SITEMAP_BYTES)
    return etree.fromstring(content, parser=etree.XMLParser(resolve_entities=False, no_network=True))


def _html_title(document: str) -> str | None:
    try:
        values = html.fromstring(document).xpath("//title/text()")
        return str(values[0]).strip() if values else None
    except (etree.ParserError, ValueError):
        return None
