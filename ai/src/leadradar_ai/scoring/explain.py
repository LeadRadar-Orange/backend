"""Human-readable 'why now' rationale derived from the scoring breakdown and ICP fit."""

from typing import Literal

from leadradar_ai.contracts import Contribution, FitResult, Reason, StoredSignal
from leadradar_ai.scoring.decay import evidence_date

RISK_NOTE_THRESHOLD = 20.0
MAX_POSITIVE_REASONS = 3


def build_why_now(
    breakdown: list[Contribution],
    strongest: dict[str, StoredSignal],
    risk: float,
    fit: FitResult,
) -> list[Reason]:
    """Select up to 3 top positive reasons, the main negative when Risk >= 20, and ICP notes."""
    reasons: list[Reason] = []

    positives = [
        item
        for item in breakdown
        if item.polarity == "positive" and item.points > 0 and item.key in strongest
    ]
    for contribution in positives[:MAX_POSITIVE_REASONS]:
        reasons.append(_signal_reason(strongest[contribution.key], "positive"))

    if risk >= RISK_NOTE_THRESHOLD:
        negatives = [
            item
            for item in breakdown
            if item.polarity == "negative" and item.points > 0 and item.key in strongest
        ]
        if negatives:
            reasons.append(_signal_reason(strongest[negatives[0].key], "negative"))

    for detail in fit.details:
        if detail["required"] and detail["status"] == "fail":
            reasons.append(Reason(text=f"Outside ICP: {detail['label']}", polarity="fit"))

    if fit.data_gaps:
        reasons.append(Reason(text=f"Unknown: {', '.join(fit.data_gaps)}", polarity="data_gap"))

    return reasons


def _signal_reason(signal: StoredSignal, polarity: Literal["positive", "negative"]) -> Reason:
    return Reason(
        text=signal.summary,
        polarity=polarity,
        signal_id=signal.id,
        source_name=signal.source_name,
        url=signal.url,
        date=evidence_date(signal),
    )
