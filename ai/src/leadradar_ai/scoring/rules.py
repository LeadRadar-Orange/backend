"""Disqualification, priority-cap, and warning rules evaluated during scoring.

Rules whose required company attribute is missing do not fire; missing data is surfaced as a
data gap rather than a disqualification verdict.
"""

from leadradar_ai.contracts import (
    CompanyProfile,
    FirmographicCondition,
    ListCondition,
    RuleConfig,
    SignalCondition,
)


def evaluate_rules(
    company: CompanyProfile,
    rules: list[RuleConfig],
    strengths: dict[str, float] | None = None,
) -> list[dict]:
    """Evaluate all configured rules and return hit descriptors for every rule that fires."""
    question_strengths = strengths or {}
    hits: list[dict] = []
    for rule in rules:
        condition = rule.parsed_condition()
        if isinstance(condition, FirmographicCondition):
            fired = _matches_firmographic(company, condition)
        elif isinstance(condition, ListCondition):
            fired = _matches_domain_list(company, condition)
        else:
            fired = _matches_signal(condition, question_strengths)

        if fired:
            hits.append(
                {
                    "rule_id": str(rule.id),
                    "name": rule.name,
                    "kind": rule.kind,
                    "action": rule.action,
                    "cap_value": rule.cap_value,
                }
            )
    return hits


def _matches_firmographic(company: CompanyProfile, condition: FirmographicCondition) -> bool:
    actual = getattr(company, condition.field)
    if actual is None:
        return False

    expected = _normalize_expected(condition.value)
    if isinstance(actual, list):
        actual_values = {item.casefold() for item in actual}
        if not actual_values:
            return False
        wanted = set(expected) if isinstance(expected, list) else {expected}
        if condition.op in ("in", "intersects", "eq"):
            return bool(actual_values & wanted)
        if condition.op == "not_in":
            return not (actual_values & wanted)
        return False

    comparable = actual.casefold() if isinstance(actual, str) else actual
    match condition.op:
        case "lt":
            return comparable < expected
        case "gt":
            return comparable > expected
        case "eq":
            return comparable == expected
        case "in" | "intersects":
            return comparable in expected
        case "not_in":
            return comparable not in expected
    return False


def _matches_domain_list(company: CompanyProfile, condition: ListCondition) -> bool:
    listed = {_normalize_domain(domain) for domain in condition.domains}
    company_domains = {
        _normalize_domain(company.domain),
        *(_normalize_domain(domain) for domain in company.own_domains),
    }
    return bool(listed & company_domains)


def _matches_signal(condition: SignalCondition, strengths: dict[str, float]) -> bool:
    return strengths.get(condition.question_key, 0.0) >= condition.min_strength


def _normalize_domain(domain: str) -> str:
    return domain.strip().lower().removeprefix("www.")


def _normalize_expected(value: object) -> object:
    if isinstance(value, str):
        return value.casefold()
    if isinstance(value, list):
        return [item.casefold() if isinstance(item, str) else item for item in value]
    return value
