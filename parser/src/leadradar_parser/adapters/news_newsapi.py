"""NewsAPI.org `/v2/everything` adapter (requires `NEWSAPI_KEY`, passed in request header)."""

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..http import HttpClient
from ..normalize import utc_datetime
from .common import make_document, search_name

API_URL = "https://newsapi.org/v2/everything"
# Developer plan retains articles up to ~1 month old.
MAX_AGE = timedelta(days=28)
TRUNCATION = re.compile(r"\s*\[\+\d+ chars\]\s*$")


class NewsApiAdapter:
    """Query NewsAPI.org for recent company articles when `NEWSAPI_KEY` is configured."""

    id = "newsapi"
    source_type = "news"
    requires_env = "NEWSAPI_KEY"
    rate_limit = RateLimit(requests=1, per_seconds=1, scope="global")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        api_key = http.settings.env(self.requires_env)
        if not api_key:
            return

        since = max(plan.since, datetime.now(UTC) - MAX_AGE)
        response = await http.get(
            API_URL,
            check_robots=False,
            attempts=1,
            # Keep credentials in headers so they never leak into cached URLs or error messages.
            headers={"X-Api-Key": api_key},
            params={
                "q": f'"{search_name(company)}"',
                "sortBy": "publishedAt",
                "pageSize": min(plan.max_items_per_source, 100),
                "from": since.strftime("%Y-%m-%dT%H:%M:%S"),
            },
        )

        for article in response.json().get("articles") or []:
            title = (article.get("title") or "").strip()
            url = article.get("url") or ""
            if not title or title == "[Removed]" or not url:
                continue

            raw_body = article.get("content") or article.get("description") or ""
            body = TRUNCATION.sub("", raw_body)
            source = article.get("source")
            publisher = source.get("name") if isinstance(source, dict) else None
            yield make_document(
                source_type="news",
                source_name=self.id,
                url=url,
                title=title,
                text=f"{title}\n{body}".strip(),
                published_at=utc_datetime(article.get("publishedAt")),
                meta={
                    "publisher": publisher,
                    "headline_only": not body,
                    "truncated": bool(body),
                },
            )
