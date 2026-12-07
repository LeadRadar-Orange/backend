"""GDELT DOC 2.0 news adapter with process-wide pacing and escalating 429 circuit breaker."""

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import ParserError, SourceRateLimited
from ..http import HttpClient, shared_lock
from ..normalize import canonicalize_url
from .common import extract_page, is_html, make_document, search_name

GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
MIN_INTERVAL_S = 5.0
GDELT_TIMEOUT_S = 30.0  # DOC API queries routinely take 10-20s
# Consecutive 429s open the circuit breaker for 60s, 120s, then 15 min.
BREAKER_PAUSES_S = (60, 120, 900)
MAX_ARTICLES = 20

# GDELT `sourcelang:` expects English language names rather than ISO 639-1 codes.
GDELT_LANGUAGES: dict[str, str] = {
    "en": "english",
    "de": "german",
    "fr": "french",
    "es": "spanish",
    "it": "italian",
    "nl": "dutch",
    "pt": "portuguese",
    "pl": "polish",
    "ro": "romanian",
    "sv": "swedish",
    "da": "danish",
    "fi": "finnish",
    "no": "norwegian",
    "cs": "czech",
    "hu": "hungarian",
}
ISO_BY_GDELT_LANGUAGE = {name: code for code, name in GDELT_LANGUAGES.items()}

# Process-wide pacing and breaker state (GDELT rate-limits per IP).
_last_request_at = 0.0
_blocked_until = 0.0
_consecutive_429 = 0


class GdeltAdapter:
    """Search GDELT DOC 2.0 for company news and fetch full article text when accessible."""

    id = "gdelt"
    source_type = "news"
    requires_env = None
    rate_limit = RateLimit(requests=1, per_seconds=5, scope="global")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        articles = await self._fetch_article_list(company, plan, http)
        limit = min(plan.max_items_per_source, MAX_ARTICLES)
        seen_urls: set[str] = set()
        emitted = 0

        for article in articles:
            document = await self._article_to_document(article, plan, http, seen_urls)
            if document is None:
                continue
            yield document
            emitted += 1
            if emitted >= limit:
                break

    @staticmethod
    def _queries(company: ResolvedCompany, plan: CollectPlan) -> list[tuple[str, str]]:
        name = search_name(company)
        lang_filters = [
            f"sourcelang:{GDELT_LANGUAGES[code]}" for code in plan.languages if code in GDELT_LANGUAGES
        ]
        queries = [(f'"{name}" {_any_of(lang_filters[:5])}'.strip(), "30d")]
        if plan.news_topics:
            topic_terms = [f'"{topic}"' if " " in topic else topic for topic in plan.news_topics[:8]]
            queries.append((f'"{name}" {_any_of(topic_terms)}', "3months"))
        return queries

    async def _fetch_article_list(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> list[dict[str, object]]:
        articles: list[dict[str, object]] = []
        for query, timespan in self._queries(company, plan):
            response = await self._search(http, query, timespan)
            try:
                payload = response.json()
            except ValueError as exc:
                # GDELT returns query syntax rejections as HTTP 200 plain text.
                raise ParserError(f"GDELT rejected query {query!r}: {response.text[:200]}") from exc
            articles.extend(payload.get("articles") or [])
        articles.sort(key=lambda item: str(item.get("seendate") or ""), reverse=True)
        return articles

    async def _article_to_document(
        self,
        item: dict[str, object],
        plan: CollectPlan,
        http: HttpClient,
        seen_urls: set[str],
    ) -> Document | None:
        url = str(item.get("url") or "")
        canonical = canonicalize_url(url) if url else ""
        if not canonical or canonical in seen_urls:
            return None
        seen_urls.add(canonical)

        published_at = _gdelt_datetime(item.get("seendate"))
        if published_at is not None and published_at < plan.since:
            return None

        title = str(item.get("title") or "").strip() or None
        text, headline_only = await _fetch_article_body(url, title, http)
        if not text:
            return None

        publisher = str(item.get("domain") or urlsplit(url).hostname or "")
        return make_document(
            source_type="news",
            source_name=self.id,
            url=url,
            title=title,
            text=text,
            published_at=published_at,
            language=_iso_language(item.get("language")),
            meta={"publisher": publisher, "headline_only": headline_only},
        )

    async def _search(self, http: HttpClient, query: str, timespan: str) -> httpx.Response:
        global _blocked_until, _consecutive_429, _last_request_at
        async with shared_lock("gdelt"):
            now = time.monotonic()
            if now < _blocked_until:
                raise SourceRateLimited("GDELT circuit breaker is open", int(_blocked_until - now) + 1)

            wait_s = MIN_INTERVAL_S - (now - _last_request_at)
            if wait_s > 0:
                await asyncio.sleep(wait_s)

            try:
                response = await http.get(
                    GDELT_URL,
                    check_robots=False,
                    attempts=1,  # backoff is handled by the circuit breaker
                    timeout=GDELT_TIMEOUT_S,
                    params={
                        "query": query,
                        "mode": "ArtList",
                        "format": "json",
                        "maxrecords": 75,
                        "sort": "DateDesc",
                        "timespan": timespan,
                    },
                )
            except SourceRateLimited as exc:
                _last_request_at = time.monotonic()
                configured_pause = BREAKER_PAUSES_S[min(_consecutive_429, len(BREAKER_PAUSES_S) - 1)]
                _consecutive_429 += 1
                pause_s = max(configured_pause, exc.retry_after_s or 0)
                _blocked_until = _last_request_at + pause_s
                raise SourceRateLimited(
                    f"GDELT rate limited; source paused for {configured_pause}s",
                    pause_s,
                ) from exc
            except BaseException:
                _last_request_at = time.monotonic()
                raise

            _consecutive_429 = 0
            if not response.extensions.get("hishel_from_cache"):
                _last_request_at = time.monotonic()
            return response


async def _fetch_article_body(url: str, title: str | None, http: HttpClient) -> tuple[str, bool]:
    """Fetch full HTML article text, falling back to the GDELT headline on paywall or HTTP error."""
    try:
        response = await http.get(url, attempts=1)
        extracted = await extract_page(response.text, url) if is_html(response) else None
        if extracted is not None:
            return extracted.text, False
    except (ParserError, httpx.HTTPError):
        pass
    return title or "", True


def _any_of(terms: list[str]) -> str:
    """Wrap OR clauses in parentheses only when multiple terms exist (GDELT syntax requirement)."""
    if not terms:
        return ""
    return terms[0] if len(terms) == 1 else f"({' OR '.join(terms)})"


def _iso_language(value: object) -> str | None:
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    return ISO_BY_GDELT_LANGUAGE.get(raw, raw if len(raw) == 2 else None)


def _gdelt_datetime(value: object) -> datetime | None:
    if not value:
        return None
    raw = str(value)
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%d%H%M%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None
