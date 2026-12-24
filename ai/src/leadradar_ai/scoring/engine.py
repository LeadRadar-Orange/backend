"""Deterministic lead scoring engine.

Formula per question and company:
    s_q      = 1 - prod_{top-k event clusters}(1 - v_cluster)
    points_q = weights[q.weight] * s_q
    Intent   = 100 * (1 - exp(-sum_{q+} points_q / tau_intent))
    Risk     = 100 * (1 - exp(-sum_{q-} points_q / tau_risk))
    Priority = 100 * (Fit/100)^fit_exp * (Intent/100)^intent_exp * (1 - risk_penalty * Risk/100)

Rules then apply on top: `exclude` sets priority to 0 and tier to "disqualified"; `cap` clamps
priority; `flag` adds a warning. Failing a must-have ICP criterion produces Fit = 0, Priority = 0,
`outside_icp = True`, and a `kind="icp"` flag in `rule_hits`.
"""

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from leadradar_ai.contracts import (
    CompanyProfile,
    Contribution,
    FitResult,
    LeadScore,
    ScoringProfile,
    ServiceBundle,
    StoredSignal,
    Tier,
)
from leadradar_ai.scoring.corroboration import cluster_signals, cluster_value
from leadradar_ai.scoring.derived import derived_signals
from leadradar_ai.scoring.explain import build_why_now
from leadradar_ai.scoring.fit import fit_score
from leadradar_ai.scoring.rules import evaluate_rules


@dataclass(frozen=True)
class _QuestionScoringSummary:
    breakdown: list[Contribution]
    strengths: dict[str, float]
    strongest: dict[str, StoredSignal]
    positive_points: float
    negative_points: float


def noisy_or(values: list[float]) -> float:
    """Combine independent evidence values in [0, 1] into a single bounded question strength."""
    complement = 1.0
    for value in values:
        clamped = min(max(value, 0.0), 1.0)
        complement *= 1.0 - clamped
    return 1.0 - complement


def saturate(points: float, tau: float) -> float:
    """Map unbounded weighted points to 0..100 with diminishing returns controlled by `tau`."""
    return 100.0 * (1.0 - math.exp(-points / tau))


def combine_priority(fit: float, intent: float, risk: float, profile: ScoringProfile) -> float:
    """Combine Fit, Intent, and Risk into an unrounded 0..100 priority score."""
    return (
        100.0
        * (fit / 100.0) ** profile.fit_exponent
        * (intent / 100.0) ** profile.intent_exponent
        * (1.0 - profile.risk_penalty * risk / 100.0)
    )


def assign_tier(priority: float, disqualified: bool, profile: ScoringProfile) -> Tier:
    """Assign lead tier from rounded priority and disqualification status."""
    if disqualified:
        return "disqualified"
    if priority >= profile.tiers["hot"]:
        return "hot"
    if priority >= profile.tiers["warm"]:
        return "warm"
    return "cold"


def lead_sort_key(score: LeadScore, company_name: str) -> tuple:
    """Canonical ranking key: priority desc, intent desc, fit desc, company name asc."""
    return (-score.priority, -score.intent, -score.fit, company_name.casefold())


def with_current_derived(
    company: CompanyProfile,
    bundle: ServiceBundle,
    signals: list[StoredSignal],
    now: datetime,
) -> list[StoredSignal]:
    """Recompute derived signals from current firmographics, reusing stored IDs when present."""
    stored_derived = {_derived_key(sig): sig for sig in signals if sig.source_type == "derived"}
    refreshed: list[StoredSignal] = []
    for fresh in derived_signals(company, bundle, now):
        existing = stored_derived.get(_derived_key(fresh))
        if existing is not None:
            refreshed.append(
                fresh.model_copy(update={"id": existing.id, "detected_at": existing.detected_at})
            )
        else:
            refreshed.append(fresh)
    non_derived = [sig for sig in signals if sig.source_type != "derived"]
    return [*non_derived, *refreshed]


def outside_icp_hit(labels: list[str]) -> dict:
    """Build the synthetic ICP flag entry added to `rule_hits` when a must-have fails."""
    return {
        "rule_id": "icp:must_have",
        "name": f"Outside ICP: {'; '.join(labels)}",
        "kind": "icp",
        "action": "flag",
        "cap_value": None,
    }


def score_company(
    company: CompanyProfile,
    bundle: ServiceBundle,
    signals: list[StoredSignal],
    now: datetime,
    *,
    include_derived: bool = True,
) -> LeadScore:
    """Compute the full LeadScore for one (company, service) pair from active stored signals."""
    profile = bundle.scoring
    effective_signals = with_current_derived(company, bundle, signals, now) if include_derived else signals
    by_question = _group_active_signals(effective_signals, profile)
    scored = _score_questions(bundle, by_question, now)

    fit = fit_score(company, bundle.icp, floor=profile.fit_floor)
    intent = saturate(scored.positive_points, profile.tau_intent)
    risk = saturate(scored.negative_points, profile.tau_risk)
    raw_priority = combine_priority(fit.fit, intent, risk, profile)

    priority, disqualified, rule_hits = _apply_rules(
        company=company,
        bundle=bundle,
        fit=fit,
        strengths=scored.strengths,
        raw_priority=raw_priority,
    )

    return LeadScore(
        company_id=company.id,
        service_id=bundle.service_id,
        scoring_profile_id=profile.id,
        fit=_round_tenths(fit.fit),
        intent=_round_tenths(intent),
        risk=_round_tenths(risk),
        priority=priority,
        tier=assign_tier(priority, disqualified, profile),
        disqualified=disqualified,
        rule_hits=rule_hits,
        fit_details=fit.details,
        breakdown=scored.breakdown,
        why_now=build_why_now(scored.breakdown, scored.strongest, risk, fit),
        data_gaps=fit.data_gaps,
        computed_at=now,
        outside_icp=not fit.must_have_passed,
    )


def _group_active_signals(
    signals: list[StoredSignal],
    profile: ScoringProfile,
) -> dict[UUID, list[StoredSignal]]:
    grouped: dict[UUID, list[StoredSignal]] = defaultdict(list)
    for signal in signals:
        if signal.status == "active" and signal.confidence >= profile.min_confidence:
            grouped[signal.question_id].append(signal)
    return grouped


def _score_questions(
    bundle: ServiceBundle,
    by_question: dict[UUID, list[StoredSignal]],
    now: datetime,
) -> _QuestionScoringSummary:
    profile = bundle.scoring
    breakdown: list[Contribution] = []
    strengths: dict[str, float] = {}
    strongest: dict[str, StoredSignal] = {}
    positive_points = 0.0
    negative_points = 0.0

    for question in bundle.questions:
        clusters = cluster_signals(by_question.get(question.id, []), profile, now)
        top_clusters = [
            (cluster_value(cluster, profile, now), cluster)
            for cluster in clusters[: profile.max_evidence_per_question]
        ]
        strength = noisy_or([value for value, _ in top_clusters])
        weight = profile.weights[question.weight]
        points = weight * strength

        strengths[question.key] = strength
        if top_clusters and top_clusters[0][0] > 0:
            strongest[question.key] = top_clusters[0][1].lead

        if question.polarity == "positive":
            positive_points += points
        else:
            negative_points += points

        breakdown.append(
            Contribution(
                question_id=question.id,
                key=question.key,
                label=question.text,
                polarity=question.polarity,
                weight=weight,
                strength=round(strength, 2),
                points=round(points, 2),
                signal_ids=[signal.id for _, cluster in top_clusters for signal in cluster.members],
            )
        )

    breakdown.sort(key=lambda item: item.points, reverse=True)
    return _QuestionScoringSummary(
        breakdown=breakdown,
        strengths=strengths,
        strongest=strongest,
        positive_points=positive_points,
        negative_points=negative_points,
    )


def _apply_rules(
    *,
    company: CompanyProfile,
    bundle: ServiceBundle,
    fit: FitResult,
    strengths: dict[str, float],
    raw_priority: float,
) -> tuple[float, bool, list[dict]]:
    rule_hits = evaluate_rules(company, bundle.rules, strengths)
    failed_must_haves = [
        detail["label"] for detail in fit.details if detail["required"] and detail["status"] == "fail"
    ]
    if failed_must_haves:
        rule_hits.append(outside_icp_hit(failed_must_haves))

    disqualified = any(hit["action"] == "exclude" for hit in rule_hits)
    caps = [hit["cap_value"] for hit in rule_hits if hit["action"] == "cap"]

    if disqualified:
        priority = 0.0
    elif caps:
        priority = min(raw_priority, *caps)
    else:
        priority = raw_priority

    return _round_tenths(priority), disqualified, rule_hits


def _round_tenths(value: float) -> float:
    return round(value, 1)


def _derived_key(signal: StoredSignal) -> tuple[UUID, str]:
    return (signal.question_id, signal.source_name)
