"""Google News RSS search adapter (headline and snippet documents, no API key required)."""

import asyncio
from collections.abc import AsyncIterator

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import ParserError
from ..http import HttpClient
from ..normalize import utc_datetime
from .common import FeedItem, make_document, parse_feed, raise_if_nothing_succeeded, search_name

RSS_URL = "https://news.google.com/rss/search"
# Google News edition parameters per ISO 639-1 language: (hl, gl, ceid)
EDITIONS: dict[str, tuple[str, str, str]] = {
    "en": ("en-US", "US", "US:en"),
    "de": ("de", "DE", "DE:de"),
    "fr": ("fr", "FR", "FR:fr"),
    "it": ("it", "IT", "IT:it"),
    "es": ("es", "ES", "ES:es"),
    "nl": ("nl", "NL", "NL:nl"),
}
MAX_EDITIONS = 2
# Fallback topic queries when a CollectPlan does not specify news_topics.
DEFAULT_TOPICS = (
    '(AI OR agentic OR automation OR robotics OR "digital transformation")',
    '(cybersecurity OR "data breach" OR ransomware OR NIS2 OR DORA)',
    '(strategy OR efficiency OR "cost reduction" OR restructuring OR CEO OR CIO)',
)


class GoogleNewsAdapter:
    """Query Google News RSS editions for company headlines and descriptions."""

    id = "google_news"
    source_type = "news"
    requires_env = None
    rate_limit = RateLimit(requests=1, per_seconds=1, scope="global")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        name = search_name(company)
        languages = _select_languages(plan.languages)
        seen_titles: set[str] = set()
        failures: list[Exception] = []
        succeeded = 0
        emitted = 0

        for query in self._queries(name, plan):
            for language in languages:
                hl, gl, ceid = EDITIONS[language]
                try:
                    items = await _fetch_edition_feed(http, query=query, hl=hl, gl=gl, ceid=ceid)
                except (ParserError, ValueError) as exc:
                    failures.append(exc)
                    continue

                succeeded += 1
                for item in items:
                    document = _build_document(
                        adapter_id=self.id,
                        item=item,
                        plan=plan,
                        query=query,
                        ceid=ceid,
                        seen_titles=seen_titles,
                    )
                    if document is None:
                        continue
                    yield document
                    emitted += 1
                    if emitted >= plan.max_items_per_source:
                        return
                await asyncio.sleep(0.1)

        raise_if_nothing_succeeded(succeeded, failures)

    @staticmethod
    def _queries(name: str, plan: CollectPlan) -> list[str]:
        base = f'"{name}"'
        if plan.news_topics:
            clauses = " OR ".join(f'"{topic}"' if " " in topic else topic for topic in plan.news_topics[:8])
            return [base, f"{base} ({clauses})"]
        return [base, *(f"{base} {clause}" for clause in DEFAULT_TOPICS)]


def _select_languages(requested: list[str]) -> list[str]:
    matched = [code for code in requested if code in EDITIONS][:MAX_EDITIONS]
    return matched or ["en"]


async def _fetch_edition_feed(
    http: HttpClient,
    *,
    query: str,
    hl: str,
    gl: str,
    ceid: str,
) -> list[FeedItem]:
    response = await http.get(
        RSS_URL,
        check_robots=False,
        attempts=1,
        params={"q": query, "hl": hl, "gl": gl, "ceid": ceid},
    )
    return parse_feed(response.content)


def _build_document(
    *,
    adapter_id: str,
    item: FeedItem,
    plan: CollectPlan,
    query: str,
    ceid: str,
    seen_titles: set[str],
) -> Document | None:
    title = _strip_publisher_suffix(item.title, item.source)
    published_at = utc_datetime(item.published)
    dedupe_key = title.casefold()
    if not title or dedupe_key in seen_titles:
        return None
    if published_at is not None and published_at < plan.since:
        return None

    seen_titles.add(dedupe_key)
    description = item.description if item.description.casefold() != dedupe_key else ""
    return make_document(
        source_type="news",
        source_name=adapter_id,
        url=item.link or RSS_URL,
        title=title,
        text=f"{title}\n{description}".strip(),
        published_at=published_at,
        meta={
            "publisher": item.source,
            "headline_only": True,
            "query": query,
            "edition": ceid,
        },
    )


def _strip_publisher_suffix(title: str, publisher: str | None) -> str:
    cleaned = title.strip()
    suffix = f" - {publisher}" if publisher else ""
    if suffix and cleaned.endswith(suffix):
        return cleaned[: -len(suffix)].strip()
    return cleaned
