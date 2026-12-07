"""V5 event clustering and multi-source corroboration (pure deterministic rules).

Multiple reprints of the same story are grouped into one event cluster so they contribute once
to noisy-OR instead of inflating the score. Independent sources confirming the same event raise
cluster confidence via 1 - prod(1 - c_i), capped at MAX_CLUSTER_CONFIDENCE, and mark the cluster
corroborated once at least two distinct source URLs agree.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from rapidfuzz import fuzz
from unidecode import unidecode

from leadradar_ai.contracts import ScoringProfile, VerifiedSignal
from leadradar_ai.scoring.decay import evidence_date, evidence_value

SIMILARITY_THRESHOLD = 82.0  # token_sort_ratio over normalized quote or summary
SUBSET_THRESHOLD = 95.0  # token_set_ratio when one text contains the other (headline vs lead)
SUBSET_MIN_TOKENS = 5  # minimum length before containment counts as a match
DATE_WINDOW_DAYS = 14
MAX_CLUSTER_CONFIDENCE = 0.98

_NON_WORD_RE = re.compile(r"[^a-z0-9]+")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")


@dataclass
class Cluster[S: VerifiedSignal]:
    """One deduplicated event backed by one or more verified signals (strongest member first)."""

    members: list[S]
    confidence: float
    sources: int

    @property
    def lead(self) -> S:
        return self.members[0]

    @property
    def corroborated(self) -> bool:
        return self.sources >= 2


def source_key(signal: VerifiedSignal) -> str:
    """Identify an independent source by host + path (ignoring scheme, www., query, and fragment)."""
    parts = urlsplit(signal.url.strip().lower())
    if parts.netloc:
        return f"{parts.netloc.removeprefix('www.')}{parts.path.rstrip('/')}"
    return str(signal.document_id)


def same_event(first: VerifiedSignal, second: VerifiedSignal) -> bool:
    """Return True when two signals for the same question describe the same underlying event."""
    if first.question_id != second.question_id:
        return False
    if (
        source_key(first) == source_key(second)
        and first.document_id == second.document_id
        and first.quote == second.quote
    ):
        return True

    first_date, second_date = evidence_date(first), evidence_date(second)
    if first_date is not None and second_date is not None:
        if abs((first_date - second_date).days) > DATE_WINDOW_DAYS:
            return False

    first_nums = _extract_numbers(first.quote) | _extract_numbers(first.summary)
    second_nums = _extract_numbers(second.quote) | _extract_numbers(second.summary)
    if first_nums and second_nums and not (first_nums <= second_nums or second_nums <= first_nums):
        return False

    return _texts_similar(first.quote, second.quote) or _texts_similar(first.summary, second.summary)


def cluster_confidence(members: Sequence[VerifiedSignal]) -> tuple[float, int]:
    """Combine per-source peak confidences across independent sources in a cluster."""
    best_by_source: dict[str, float] = {}
    for signal in members:
        key = source_key(signal)
        best_by_source[key] = max(best_by_source.get(key, 0.0), signal.confidence)

    source_count = len(best_by_source)
    peak = max(best_by_source.values())
    if source_count < 2:
        return peak, source_count

    complement = 1.0
    for conf in best_by_source.values():
        complement *= 1.0 - conf
    combined = max(peak, min(MAX_CLUSTER_CONFIDENCE, 1.0 - complement))
    return combined, source_count


def cluster_signals[S: VerifiedSignal](
    signals: Sequence[S],
    profile: ScoringProfile,
    now: datetime,
) -> list[Cluster[S]]:
    """Group related signals with single-linkage union-find and sort clusters by value descending."""
    count = len(signals)
    if count == 0:
        return []
    if count == 1:
        only = signals[0]
        return [Cluster(members=[only], confidence=only.confidence, sources=1)]

    parents = list(range(count))

    def find_root(idx: int) -> int:
        while parents[idx] != idx:
            parents[idx] = parents[parents[idx]]
            idx = parents[idx]
        return idx

    for left in range(count):
        for right in range(left + 1, count):
            root_left = find_root(left)
            root_right = find_root(right)
            if root_left != root_right and same_event(signals[left], signals[right]):
                parents[root_right] = root_left

    grouped: dict[int, list[S]] = {}
    for idx, signal in enumerate(signals):
        grouped.setdefault(find_root(idx), []).append(signal)

    clusters: list[Cluster[S]] = []
    for members in grouped.values():
        members.sort(key=lambda sig: evidence_value(sig, profile, now), reverse=True)
        confidence, sources = cluster_confidence(members)
        clusters.append(Cluster(members=members, confidence=confidence, sources=sources))

    clusters.sort(key=lambda cluster: cluster_value(cluster, profile, now), reverse=True)
    return clusters


def cluster_value(cluster: Cluster, profile: ScoringProfile, now: datetime) -> float:
    """Evaluate a cluster using its strongest member and combined multi-source confidence."""
    return evidence_value(cluster.lead, profile, now, confidence=cluster.confidence)


def _normalize_text(text: str) -> str:
    return _NON_WORD_RE.sub(" ", unidecode(text).casefold()).strip()


def _extract_numbers(text: str) -> set[str]:
    return {match.replace(",", "").replace(".", "") for match in _NUMBER_RE.findall(text)}


def _texts_similar(first: str, second: str) -> bool:
    norm_first, norm_second = _normalize_text(first), _normalize_text(second)
    if not norm_first or not norm_second:
        return False
    if fuzz.token_sort_ratio(norm_first, norm_second) >= SIMILARITY_THRESHOLD:
        return True
    shorter_tokens = min(len(norm_first.split()), len(norm_second.split()))
    return (
        shorter_tokens >= SUBSET_MIN_TOKENS
        and fuzz.token_set_ratio(norm_first, norm_second) >= SUBSET_THRESHOLD
    )
