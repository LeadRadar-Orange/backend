"""Deterministic regulatory scope signals (NIS2 and DORA) derived from firmographics.

Derived signals attach to a service's positive `compliance` question (if present). They are
persisted alongside extracted signals so score breakdown IDs resolve to stored rows, and
recomputed from current firmographics during scoring while reusing stored IDs.
"""

from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from leadradar_ai.contracts import (
    CompanyProfile,
    QuestionConfig,
    ServiceBundle,
    StoredSignal,
    Strength,
    VerifiedSignal,
)

EU_COUNTRIES = frozenset(
    [
        "AT",
        "BE",
        "BG",
        "HR",
        "CY",
        "CZ",
        "DK",
        "EE",
        "FI",
        "FR",
        "DE",
        "GR",
        "HU",
        "IE",
        "IT",
        "LV",
        "LT",
        "LU",
        "MT",
        "NL",
        "PL",
        "PT",
        "RO",
        "SK",
        "SI",
        "ES",
        "SE",
    ]
)

# Parser taxonomy industry IDs -> NIS2 Annex (I: high criticality, II: other critical sectors)
NIS2_ANNEX: dict[str, str] = {
    "energy_utilities": "I",
    "oil_gas": "I",
    "airlines": "I",
    "rail": "I",
    "logistics": "I",
    "banking": "I",
    "financial_markets": "I",
    "healthcare": "I",
    "pharma": "I",
    "water": "I",
    "digital_infrastructure": "I",
    "telecom": "I",
    "public_sector": "I",
    "it_services": "I",
    "postal_courier": "II",
    "chemicals": "II",
    "food_beverage": "II",
    "manufacturing": "II",
    "automotive": "II",
    "medical_devices": "II",
}

DORA_INDUSTRIES = frozenset({"banking", "insurance", "financial_markets"})
NIS2_MIN_EMPLOYEES = 50
NIS2_MIN_REVENUE_EUR = 10_000_000

NIS2_URL = "https://eur-lex.europa.eu/eli/dir/2022/2555/oj"
DORA_URL = "https://eur-lex.europa.eu/eli/reg/2022/2554/oj"
DERIVED_VERSION = "derived@v1"

NIS2_STRENGTH: Strength = "weak"
DORA_STRENGTH: Strength = "moderate"
CONFIDENCE = 0.8


def derived_signals(
    company: CompanyProfile,
    bundle: ServiceBundle,
    now: datetime,
) -> list[StoredSignal]:
    """Generate deterministic NIS2 / DORA regulatory scope signals for EU companies."""
    question = _compliance_question(bundle)
    country = (company.country_code or "").upper()
    if question is None or country not in EU_COUNTRIES:
        return []

    industries = set(company.industry_ids)
    signals: list[StoredSignal] = []

    nis2_signal = _build_nis2_signal(company, bundle, question, country, industries, now)
    if nis2_signal is not None:
        signals.append(nis2_signal)

    dora_signal = _build_dora_signal(company, bundle, question, country, industries, now)
    if dora_signal is not None:
        signals.append(dora_signal)

    return signals


def derived_for_store(
    company: CompanyProfile,
    bundle: ServiceBundle,
    now: datetime,
) -> list[VerifiedSignal]:
    """Convert derived signals to `VerifiedSignal` instances for persistence via `save_extraction`."""
    verified_fields = set(VerifiedSignal.model_fields)
    return [
        VerifiedSignal(**signal.model_dump(include=verified_fields))
        for signal in derived_signals(company, bundle, now)
    ]


def derived_fingerprint(
    company: CompanyProfile,
    bundle: ServiceBundle,
    now: datetime,
) -> str:
    """Stable digest included in the extraction fingerprint so firmographic changes trigger refresh."""
    return ";".join(
        sorted(
            f"{signal.source_name}|{signal.strength}|{signal.quote}"
            for signal in derived_signals(company, bundle, now)
        )
    )


def _compliance_question(bundle: ServiceBundle) -> QuestionConfig | None:
    return next(
        (
            question
            for question in bundle.questions
            if question.category == "compliance" and question.polarity == "positive"
        ),
        None,
    )


def _build_nis2_signal(
    company: CompanyProfile,
    bundle: ServiceBundle,
    question: QuestionConfig,
    country: str,
    industries: set[str],
    now: datetime,
) -> StoredSignal | None:
    matched_sectors = sorted(sector for sector in industries if sector in NIS2_ANNEX)
    if not matched_sectors or not _meets_nis2_size_cap(company):
        return None

    annexes = {NIS2_ANNEX[sector] for sector in matched_sectors}
    annex = "I" if "I" in annexes else "II"
    sectors_csv = ", ".join(matched_sectors)
    return _make_derived_signal(
        company=company,
        bundle=bundle,
        question=question,
        now=now,
        kind="nis2",
        strength=NIS2_STRENGTH,
        source_name="NIS2 scope (firmographics)",
        url=NIS2_URL,
        quote=f"{company.name}: {sectors_csv} (NIS2 Annex {annex}), {country}, {_format_size(company)}.",
        summary=(
            f"Likely in NIS2 scope: {sectors_csv.replace('_', ' ')} company in the EU of NIS2 size "
            f"(Annex {annex})."
        ),
    )


def _build_dora_signal(
    company: CompanyProfile,
    bundle: ServiceBundle,
    question: QuestionConfig,
    country: str,
    industries: set[str],
    now: datetime,
) -> StoredSignal | None:
    finance_sectors = sorted(industries & DORA_INDUSTRIES)
    if not finance_sectors:
        return None

    return _make_derived_signal(
        company=company,
        bundle=bundle,
        question=question,
        now=now,
        kind="dora",
        strength=DORA_STRENGTH,
        source_name="DORA scope (firmographics)",
        url=DORA_URL,
        quote=f"{company.name}: {', '.join(finance_sectors)}, {country}.",
        summary="In DORA scope: EU financial entity subject to the Digital Operational Resilience Act.",
    )


def _meets_nis2_size_cap(company: CompanyProfile) -> bool:
    enough_employees = company.employees is not None and company.employees >= NIS2_MIN_EMPLOYEES
    enough_revenue = company.revenue_eur is not None and company.revenue_eur > NIS2_MIN_REVENUE_EUR
    return enough_employees or enough_revenue


def _format_size(company: CompanyProfile) -> str:
    parts: list[str] = []
    if company.employees is not None:
        parts.append(f"{company.employees:,} employees")
    if company.revenue_eur is not None:
        parts.append(f"€{company.revenue_eur / 1e6:,.0f}M revenue")
    return " and ".join(parts)


def _make_derived_signal(
    *,
    company: CompanyProfile,
    bundle: ServiceBundle,
    question: QuestionConfig,
    now: datetime,
    kind: str,
    strength: Strength,
    source_name: str,
    url: str,
    quote: str,
    summary: str,
) -> StoredSignal:
    document_id = uuid5(NAMESPACE_URL, f"leadradar:derived:{kind}:{company.id}")
    signal_id = uuid5(
        NAMESPACE_URL, f"leadradar:derived:{kind}:{company.id}:{bundle.service_id}:{question.id}"
    )
    return StoredSignal(
        id=signal_id,
        detected_at=now,
        question_id=question.id,
        question_key=question.key,
        question_version=question.version,
        category=question.category,
        polarity=question.polarity,
        document_id=document_id,
        chunk_id=None,
        url=url,
        source_type="derived",
        source_name=source_name,
        quote=quote,
        quote_start=None,
        quote_end=None,
        summary=summary,
        strength=strength,
        confidence=CONFIDENCE,
        reliability=bundle.scoring.reliability.get("derived", 0.7),
        event_date=None,
        published_at=None,
        flags={"derived"},
        model=None,
        prompt_version=DERIVED_VERSION,
    )
