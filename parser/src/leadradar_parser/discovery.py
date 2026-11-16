from .contracts import CompanyCandidate, DiscoveryQuery
from .http import HttpClient, create_http_client
from .wikidata import DISCOVERY_BUDGET_S, discover_companies


async def discover(
    query: DiscoveryQuery, *, http: HttpClient | None = None, time_budget_s: float = DISCOVERY_BUDGET_S
) -> list[CompanyCandidate]:
    """Stops querying once `time_budget_s` is spent and returns what the finished lookups found."""
    if http is not None:
        return await discover_companies(query, http, time_budget_s=time_budget_s)
    async with create_http_client() as owned_http:
        return await discover_companies(query, owned_http, time_budget_s=time_budget_s)
