"""Crunchbase API v4 registry adapter (requires `CRUNCHBASE_API_KEY` header credential)."""

from collections.abc import AsyncIterator
from typing import Any

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import SourceRequestFailed
from ..http import HttpClient
from .common import make_document

API_URL = "https://api.crunchbase.com/api/v4"
FIELDS = (
    "short_description,categories,num_employees_enum,funding_total,location_identifiers,founder_identifiers"
)


class CrunchbaseAdapter:
    """Fetch organization overview, funding, headcount, and founders from Crunchbase API v4."""

    id = "crunchbase"
    source_type = "registry"
    requires_env = "CRUNCHBASE_API_KEY"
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

        # Keep credentials in headers so they never leak into URLs or error logs.
        headers = {"X-cb-user-key": api_key}
        permalink = await _resolve_permalink(company, http, headers)
        if not permalink:
            return

        try:
            response = await http.get(
                f"{API_URL}/entities/organizations/{permalink}",
                check_robots=False,
                attempts=1,
                headers=headers,
                params={"field_ids": FIELDS},
            )
        except SourceRequestFailed:
            return

        properties: dict[str, Any] = response.json().get("properties") or {}
        funding = (properties.get("funding_total") or {}).get("value_usd")
        lines = _format_profile_lines(company.name, properties, funding)
        yield make_document(
            source_type="registry",
            source_name=self.id,
            url=f"https://www.crunchbase.com/organization/{permalink}",
            title=f"{company.name} — Crunchbase profile",
            text="\n".join(lines),
            meta={
                "crunchbase_permalink": permalink,
                "funding_total_usd": funding,
                "num_employees": properties.get("num_employees_enum"),
                "structured": properties,
            },
        )


async def _resolve_permalink(
    company: ResolvedCompany,
    http: HttpClient,
    headers: dict[str, str],
) -> str | None:
    if company.firmographics and company.firmographics.crunchbase_id:
        return company.firmographics.crunchbase_id

    response = await http.get(
        f"{API_URL}/autocompletes",
        check_robots=False,
        attempts=1,
        headers=headers,
        params={"query": company.name, "collection_ids": "organizations", "limit": 1},
    )
    entities = response.json().get("entities") or []
    if not entities:
        return None
    return (entities[0].get("identifier") or {}).get("permalink")


def _format_profile_lines(
    fallback_name: str,
    properties: dict[str, Any],
    funding: object,
) -> list[str]:
    display_name = (properties.get("identifier") or {}).get("value") or fallback_name
    lines = [
        f"Company: {display_name}",
        f"Description: {properties.get('short_description') or ''}",
        f"Categories: {', '.join(_extract_values(properties.get('categories')))}",
        f"Total funding (USD): {funding if funding is not None else 'n/a'}",
        f"Employees: {properties.get('num_employees_enum') or 'n/a'}",
        f"Headquarters: {', '.join(_extract_values(properties.get('location_identifiers'))) or 'n/a'}",
    ]
    founders = _extract_values(properties.get("founder_identifiers"))
    if founders:
        lines.append(f"Founders: {', '.join(founders)}")
    return lines


def _extract_values(items: object) -> list[str]:
    """Extract display values from Crunchbase identifier objects or plain strings."""
    if not isinstance(items, list):
        return []
    values = [item.get("value") if isinstance(item, dict) else item for item in items]
    return [str(value) for value in values if value]
