"""Self-hosted RSSHub news adapter (requires `RSSHUB_BASE_URL`)."""

from collections.abc import AsyncIterator
from urllib.parse import quote

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import ParserError
from ..http import HttpClient
from ..normalize import utc_datetime
from .common import make_document, parse_feed, raise_if_nothing_succeeded, search_name
from .news_google import GoogleNewsAdapter


class RSSHubAdapter:
    """Fetch keyword news RSS feeds from a self-hosted RSSHub instance.

    Disabled unless `RSSHUB_BASE_URL` is configured because the public `rsshub.app` host
    blocks automated clients behind a Cloudflare challenge.
    """

    id = "rsshub"
    source_type = "news"
    requires_env = "RSSHUB_BASE_URL"
    rate_limit = RateLimit(requests=1, per_seconds=1, scope="global")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        base_url = (http.settings.env(self.requires_env) or "").rstrip("/")
        if not base_url:
            return

        route = "/" + http.settings.rsshub_route.lstrip("/")
        seen_links: set[str] = set()
        failures: list[Exception] = []
        succeeded = 0
        emitted = 0

        for query in self.queries(company, plan):
            feed_url = base_url + route.replace("{query}", quote(query, safe=""))
            try:
                response = await http.get(feed_url, check_robots=False, attempts=1)
                items = parse_feed(response.content)
            except (ParserError, ValueError) as exc:
                failures.append(exc)
                continue

            succeeded += 1
            for item in items:
                published_at = utc_datetime(item.published)
                if not item.title or not item.link or item.link in seen_links:
                    continue
                if published_at is not None and published_at < plan.since:
                    continue
                seen_links.add(item.link)
                yield make_document(
                    source_type="news",
                    source_name=self.id,
                    url=item.link,
                    title=item.title,
                    text=f"{item.title}\n{item.description}".strip(),
                    published_at=published_at,
                    meta={
                        "feed": feed_url,
                        "query": query,
                        "publisher": item.source,
                        "headline_only": True,
                    },
                )
                emitted += 1
                if emitted >= plan.max_items_per_source:
                    return

        raise_if_nothing_succeeded(succeeded, failures)

    @staticmethod
    def queries(company: ResolvedCompany, plan: CollectPlan) -> list[str]:
        """Reuse Google News query templates for the company search name and plan topics."""
        return GoogleNewsAdapter._queries(search_name(company), plan)
