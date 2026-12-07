"""Ideal Customer Profile (ICP) fit calculation.

Must-have criteria gate the company: a known failure sets Fit = 0 (outside ICP), while missing
data passes and is recorded as a data gap. Nice-to-have criteria compute a weighted share
(unknown attributes receive half credit plus a data gap), scaled between `floor` and 100.
"""

from collections.abc import Callable
from dataclasses import dataclass

from leadradar_ai.contracts import CompanyProfile, Criterion, FitResult, ICPConfig

_UNKNOWN: bool | None = None  # tri-state evaluation: True = match, False = fail/no_match, None = unknown


@dataclass(frozen=True)
class _MustHaveCheck:
    criterion: str
    field: str
    result: bool | None
    label: str


def fit_score(
    company: CompanyProfile,
    icp: ICPConfig,
    floor: float = 0.0,
    unknown_penalty: float = 0.0,
) -> FitResult:
    """Compute ICP fit (0..100), must-have gate status, criterion breakdown, and missing fields."""
    details: list[dict] = []
    gaps: list[str] = []

    def record_gap(field_name: str | None) -> None:
        if field_name and field_name not in gaps:
            gaps.append(field_name)

    must_have_passed = True
    unknown_must_have_fields: set[str] = set()
    for check in _evaluate_must_haves(company, icp):
        details.append(
            {
                "criterion": check.criterion,
                "required": True,
                "status": _format_status(check.result, required=True),
                "label": check.label,
            }
        )
        if check.result is None:
            record_gap(check.field)
            unknown_must_have_fields.add(check.field)
        elif not check.result:
            must_have_passed = False

    total_weight = 0.0
    matched_weight = 0.0
    for criterion in icp.nice_to_have:
        evaluator, field_name = _NICE_EVALUATORS[criterion.kind]
        outcome = evaluator(company, criterion.values)
        details.append(
            {
                "criterion": criterion.kind,
                "required": False,
                "status": _format_status(outcome, required=False),
                "label": _nice_label(criterion),
                "weight": criterion.weight,
            }
        )
        total_weight += criterion.weight
        if outcome is None:
            matched_weight += 0.5 * criterion.weight
            record_gap(field_name)
        elif outcome:
            matched_weight += criterion.weight

    if not must_have_passed:
        fit = 0.0
    elif total_weight == 0.0:
        fit = 100.0
    else:
        fit = floor + (100.0 - floor) * (matched_weight / total_weight)

    fit *= (1.0 - unknown_penalty) ** len(unknown_must_have_fields)
    return FitResult(fit=fit, must_have_passed=must_have_passed, details=details, data_gaps=gaps)


def _evaluate_must_haves(company: CompanyProfile, icp: ICPConfig) -> list[_MustHaveCheck]:
    checks: list[_MustHaveCheck] = []
    if icp.countries:
        checks.append(
            _MustHaveCheck(
                criterion="countries",
                field="country_code",
                result=_country_in(company, icp.countries),
                label=f"Country in {', '.join(icp.countries)}",
            )
        )
    if icp.industries_any:
        checks.append(
            _MustHaveCheck(
                criterion="industries_any",
                field="industry_ids",
                result=_industry_in(company, icp.industries_any),
                label=f"Industry in {', '.join(icp.industries_any)}",
            )
        )
    if icp.employees_min is not None:
        result = _UNKNOWN if company.employees is None else company.employees >= icp.employees_min
        checks.append(
            _MustHaveCheck(
                criterion="employees_min",
                field="employees",
                result=result,
                label=f"At least {icp.employees_min:,} employees",
            )
        )
    if icp.employees_max is not None:
        result = _UNKNOWN if company.employees is None else company.employees <= icp.employees_max
        checks.append(
            _MustHaveCheck(
                criterion="employees_max",
                field="employees",
                result=result,
                label=f"At most {icp.employees_max:,} employees",
            )
        )
    if icp.revenue_min_eur is not None:
        result = _UNKNOWN if company.revenue_eur is None else company.revenue_eur >= icp.revenue_min_eur
        checks.append(
            _MustHaveCheck(
                criterion="revenue_min_eur",
                field="revenue_eur",
                result=result,
                label=f"Revenue at least €{icp.revenue_min_eur:,}",
            )
        )
    return checks


def _country_in(company: CompanyProfile, values: list) -> bool | None:
    if not company.country_code:
        return _UNKNOWN
    allowed = {str(item).upper() for item in values}
    return company.country_code.upper() in allowed


def _industry_in(company: CompanyProfile, values: list) -> bool | None:
    if not company.industry_ids:
        return _UNKNOWN
    return bool(set(company.industry_ids) & {str(item) for item in values})


def _employees_between(company: CompanyProfile, values: list) -> bool | None:
    if company.employees is None:
        return _UNKNOWN
    lower = int(values[0]) if values else 0
    upper = int(values[1]) if len(values) > 1 else None
    return company.employees >= lower and (upper is None or company.employees <= upper)


def _revenue_at_least(company: CompanyProfile, values: list) -> bool | None:
    if company.revenue_eur is None:
        return _UNKNOWN
    return company.revenue_eur >= int(values[0])


def _tag_in(company: CompanyProfile, values: list) -> bool | None:
    # User-assigned tags are closed-world: absence means no match, never unknown.
    return bool(set(company.tags) & {str(item) for item in values})


_NICE_EVALUATORS: dict[str, tuple[Callable[[CompanyProfile, list], bool | None], str | None]] = {
    "country_in": (_country_in, "country_code"),
    "industry_in": (_industry_in, "industry_ids"),
    "employees_between": (_employees_between, "employees"),
    "revenue_at_least": (_revenue_at_least, "revenue_eur"),
    "tag_in": (_tag_in, None),
}


def _format_status(result: bool | None, *, required: bool) -> str:
    if result is None:
        return "unknown"
    if required:
        return "pass" if result else "fail"
    return "match" if result else "no_match"


def _nice_label(criterion: Criterion) -> str:
    joined = ", ".join(str(value) for value in criterion.values)
    labels = {
        "country_in": f"Country in {joined}",
        "industry_in": f"Industry in {joined}",
        "employees_between": f"Employees between {joined.replace(', ', ' and ')}",
        "revenue_at_least": f"Revenue at least €{joined}",
        "tag_in": f"Tagged {joined}",
    }
    return labels[criterion.kind]
