"""Time-decay, source reliability, and single-evidence valuation.

Evidence value:
    v_e = strength_values[strength] * confidence * reliability(source) * 0.5 ** (age_days / half_life)

Age is measured from `event_date` (falling back to `published_at`). Undated signals decay from
`fetched_at` (or `detected_at` on older stored rows), clamped to at least `profile.undated_age_days`
so undated evidence never looks as fresh as evidence dated today.
"""

from datetime import date, datetime

from leadradar_ai.contracts import ScoringProfile, VerifiedSignal


def evidence_date(signal: VerifiedSignal) -> date | None:
    """Return the event date when known, else the publication date, else None."""
    if signal.event_date is not None:
        return signal.event_date
    return signal.published_at.date() if signal.published_at else None


def age_days(signal: VerifiedSignal, now: datetime) -> int | None:
    """Non-negative age in days from `evidence_date`, or None for undated signals."""
    dated = evidence_date(signal)
    return None if dated is None else max(0, (now.date() - dated).days)


def undated_age_days(signal: VerifiedSignal, profile: ScoringProfile, now: datetime) -> int:
    """Effective age of an undated signal: max(document observation age, profile.undated_age_days)."""
    reference = signal.fetched_at or getattr(signal, "detected_at", None)
    observed_days = max(0, (now.date() - reference.date()).days) if reference is not None else 0
    return max(observed_days, profile.undated_age_days)


def decay_factor(signal: VerifiedSignal, profile: ScoringProfile, now: datetime) -> float:
    """Exponential half-life decay factor in (0, 1], or 1.0 when the source type does not decay."""
    half_life = profile.half_life_days.get(signal.source_type)
    if half_life is None:
        return 1.0
    days = age_days(signal, now)
    if days is None:
        days = undated_age_days(signal, profile, now)
    return 0.5 ** (days / half_life)


def reliability_of(signal: VerifiedSignal, profile: ScoringProfile) -> float:
    """Look up current source reliability from `profile`, honoring headline-only downgrades."""
    if "headline_only" in signal.flags and "headline_only" in profile.reliability:
        return profile.reliability["headline_only"]
    return profile.reliability.get(signal.source_type, signal.reliability)


def evidence_value(
    signal: VerifiedSignal,
    profile: ScoringProfile,
    now: datetime,
    confidence: float | None = None,
) -> float:
    """Score one verified signal; pass `confidence` to evaluate a corroborated cluster."""
    effective_confidence = signal.confidence if confidence is None else confidence
    return (
        profile.strength_values[signal.strength]
        * effective_confidence
        * reliability_of(signal, profile)
        * decay_factor(signal, profile, now)
    )
