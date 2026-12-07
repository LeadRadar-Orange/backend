"""Have I Been Pwned public breach catalogue adapter (no API key, CC BY 4.0 attribution)."""

from collections.abc import AsyncIterator
from datetime import datetime
from time import monotonic
from typing import Any

from ..contracts import CollectPlan, Document, RateLimit, ResolvedCompany
from ..errors import ParserError
from ..http import HttpClient, shared_lock
from ..normalize import utc_datetime
from .common import make_document, plain_text

CATALOGUE_URL = "https://haveibeenpwned.com/api/v3/breaches"
ATTRIBUTION = "Have I Been Pwned (CC BY 4.0)"
CATALOGUE_TTL_S = 86_400.0

# Process-wide daily cache of the public breach catalogue (~1 MB, ~1,000 entries).
_catalogue: tuple[float, list[dict[str, Any]]] | None = None


class HibpAdapter:
    """Match a company's own domains against the public HIBP breach catalogue."""

    id = "hibp"
    source_type = "incident"
    requires_env = None
    rate_limit = RateLimit(requests=1, per_seconds=86_400, scope="global")

    async def fetch(
        self,
        company: ResolvedCompany,
        plan: CollectPlan,
        http: HttpClient,
    ) -> AsyncIterator[Document]:
        domains = company_domains(company)
        if not domains:
            return

        breaches = await breach_catalogue(http)
        ordered = sorted(breaches, key=lambda item: str(item.get("AddedDate") or ""), reverse=True)
        emitted = 0

        for breach in ordered:
            if not _matches_company_domain(str(breach.get("Domain") or ""), domains):
                continue
            if breach.get("IsFabricated") or breach.get("IsSpamList"):
                continue

            added = utc_datetime(breach.get("AddedDate"))
            breach_date = utc_datetime(breach.get("BreachDate"))
            latest_date = max((dt for dt in (added, breach_date) if dt is not None), default=None)
            if latest_date is not None and latest_date < plan.since:
                continue

            yield _build_breach_document(breach, added)
            emitted += 1
            if emitted >= plan.max_items_per_source:
                return


async def breach_catalogue(http: HttpClient) -> list[dict[str, Any]]:
    """Fetch and cache the HIBP breach catalogue once per day across the process."""
    global _catalogue
    async with shared_lock("hibp"):
        if _catalogue is not None and _catalogue[0] > monotonic():
            return _catalogue[1]
        response = await http.get(CATALOGUE_URL, headers={"Accept": "application/json"})
        payload = response.json()
        if not isinstance(payload, list):
            raise ParserError("HIBP returned an unexpected breach catalogue")
        breaches = [entry for entry in payload if isinstance(entry, dict)]
        _catalogue = (monotonic() + CATALOGUE_TTL_S, breaches)
        return breaches


def company_domains(company: ResolvedCompany) -> set[str]:
    """Return the company's own domains, excluding any hosted ATS domain discovered during resolve."""
    ats_host = company.ats.host.lower() if company.ats and company.ats.host else None
    candidates = {company.domain, *company.own_domains}
    return {
        domain.lower().removeprefix("www.")
        for domain in candidates
        if domain and domain.lower() != ats_host and "." in domain
    }


def _matches_company_domain(breach_domain: str, own_domains: set[str]) -> bool:
    host = breach_domain.lower().strip().removeprefix("www.")
    if not host:
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in own_domains)


def _build_breach_document(breach: dict[str, Any], added: datetime | None) -> Document:
    name = str(breach.get("Name") or "")
    title = str(breach.get("Title") or name)
    data_classes = [str(item) for item in breach.get("DataClasses") or []]
    pwn_count = breach.get("PwnCount")
    description = plain_text(str(breach.get("Description") or ""))
    lines = [
        f"Data breach: {title} ({breach.get('Domain')})",
        f"Breach date: {breach.get('BreachDate') or 'unknown'}",
        f"Added to Have I Been Pwned: {str(breach.get('AddedDate') or 'unknown')[:10]}",
        f"Accounts affected: {pwn_count if pwn_count is not None else 'unknown'}",
        f"Compromised data: {', '.join(data_classes) or 'unknown'}",
        f"Verified: {'yes' if breach.get('IsVerified') else 'no'}",
        description,
        f"Source: {ATTRIBUTION}",
    ]
    return make_document(
        source_type="incident",
        source_name="hibp",
        url=f"https://haveibeenpwned.com/PwnedWebsites#{name}",
        title=f"{title} data breach",
        text="\n".join(line for line in lines if line),
        # Use HIBP AddedDate as published_at because the disclosure became public then.
        published_at=added,
        language="en",
        meta={
            "attribution": ATTRIBUTION,
            "breach_name": name,
            "breach_domain": breach.get("Domain"),
            "breach_date": breach.get("BreachDate"),
            "pwn_count": pwn_count,
            "data_classes": data_classes,
            "is_verified": bool(breach.get("IsVerified")),
            "is_sensitive": bool(breach.get("IsSensitive")),
        },
    )
