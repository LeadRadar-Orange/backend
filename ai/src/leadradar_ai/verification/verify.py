"""Deterministic verification gates (V1-V5) turning raw LLM answers into VerifiedSignals.

V1 quote      - Match the quote verbatim (or fuzzy >= 90 with a 0.9x confidence penalty) in the
                cited snippet text or title, recovering document character offsets.
V2 subject    - Require subject == "target_company" and, for third-party sources, verify in code
                that the company is mentioned near the quote (or in the headline for lead text).
V3 recency    - Clamp event_date <= min(published_at, today); undated evidence uses fetched_at
                with the "undated" flag; reject evidence older than question.recency_days.
V4 answer     - Require adjusted confidence >= min_confidence; a "yes" with zero surviving
                evidence downgrades to "unclear"; evidence attached to "no"/"unclear" is ignored.
V5 clustering - Cluster reprints of the same event, flag clusters backed by >= 2 independent
                sources as "corroborated", and cap to max_evidence_per_question clusters.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from leadradar_ai.contracts import (
    CompanyProfile,
    QuestionConfig,
    RejectedEvidence,
    RejectReason,
    ServiceBundle,
    SignalFlag,
    Snippet,
    VerifiedSignal,
)
from leadradar_ai.extraction.extract import ServiceExtraction
from leadradar_ai.extraction.schema import Answer, Evidence
from leadradar_ai.retrieval.entity import CONTEXT_CHARS, find_mentions, is_own_source, mentioned_near
from leadradar_ai.scoring.corroboration import cluster_signals
from leadradar_ai.scoring.decay import reliability_of
from leadradar_ai.verification.quotes import find_quote

FUZZY_CONFIDENCE_FACTOR = 0.9
SUBJECT_WINDOW_CHARS = CONTEXT_CHARS
MAX_CLUSTER_MEMBERS = 3  # reprints retained per event for corroboration visibility

FinalAnswer = Literal["yes", "no", "unclear"]


@dataclass
class VerificationResult:
    """Verified signals, rejected evidence records, and post-V4 final answers per question."""

    signals: list[VerifiedSignal] = field(default_factory=list)
    rejected: list[RejectedEvidence] = field(default_factory=list)
    final_answers: dict[str, FinalAnswer] = field(default_factory=dict)


@dataclass(frozen=True)
class _LocatedQuote:
    quote: str
    doc_start: int | None
    doc_end: int | None
    local_start: int | None
    local_end: int | None
    fuzzy: bool
    from_title: bool


def verify_extraction(
    extraction: ServiceExtraction,
    bundle: ServiceBundle,
    snippets: list[Snippet],
    now: datetime,
    prompt_version: str,
    company: CompanyProfile | None = None,
) -> VerificationResult:
    """Verify every extracted answer for `bundle`; passing `company` enables the code-level V2 check."""
    snippets_by_id = {snippet.id: snippet for snippet in snippets}
    profile = bundle.scoring
    result = VerificationResult()

    for question in bundle.questions:
        qid = str(question.id)
        answer = extraction.answers.get(qid)
        if answer is None or answer.answer != "yes":
            result.final_answers[qid] = answer.answer if answer else "unclear"
            continue

        verified = _verify_question_evidence(
            question=question,
            answer=answer,
            snippets_by_id=snippets_by_id,
            bundle=bundle,
            now=now,
            model=extraction.model,
            prompt_version=prompt_version,
            company=company,
            rejected=result.rejected,
        )

        for cluster in cluster_signals(verified, profile, now)[: profile.max_evidence_per_question]:
            members = cluster.members[:MAX_CLUSTER_MEMBERS]
            if cluster.corroborated:
                members = [
                    signal.model_copy(update={"flags": signal.flags | {"corroborated"}}) for signal in members
                ]
            result.signals.extend(members)

        if verified:
            result.final_answers[qid] = "yes"
        else:
            result.final_answers[qid] = "unclear"
            if not answer.evidence:
                result.rejected.append(_reject(question, "", "", "no_evidence_for_yes"))

    return result


def _verify_question_evidence(
    *,
    question: QuestionConfig,
    answer: Answer,
    snippets_by_id: dict[str, Snippet],
    bundle: ServiceBundle,
    now: datetime,
    model: str | None,
    prompt_version: str,
    company: CompanyProfile | None,
    rejected: list[RejectedEvidence],
) -> list[VerifiedSignal]:
    accepted: list[VerifiedSignal] = []
    seen_quotes: set[tuple] = set()
    for ev in answer.evidence:
        outcome = _verify_evidence(
            question=question,
            answer=answer,
            ev=ev,
            snippets=snippets_by_id,
            bundle=bundle,
            now=now,
            model=model,
            prompt_version=prompt_version,
            company=company,
        )
        if isinstance(outcome, RejectedEvidence):
            rejected.append(outcome)
            continue
        dedupe_key = (outcome.document_id, outcome.quote_start, outcome.quote_end, outcome.quote)
        if dedupe_key not in seen_quotes:
            seen_quotes.add(dedupe_key)
            accepted.append(outcome)
    return accepted


def _verify_evidence(
    *,
    question: QuestionConfig,
    answer: Answer,
    ev: Evidence,
    snippets: dict[str, Snippet],
    bundle: ServiceBundle,
    now: datetime,
    model: str | None,
    prompt_version: str,
    company: CompanyProfile | None,
) -> VerifiedSignal | RejectedEvidence:
    snippet = snippets.get(ev.snippet_id.strip())
    if snippet is None:
        return _reject(question, ev.snippet_id, ev.quote, "quote_not_found")

    # V1: align quote in snippet body or title
    located = _locate_quote(ev.quote, snippet)
    if located is None:
        return _reject(question, snippet.id, ev.quote, "quote_not_found")

    # V2: confirm the quote is about the target company
    if ev.subject != "target_company":
        return _reject(question, snippet.id, located.quote, "wrong_subject")
    if company is not None and not _subject_confirmed(
        snippet, company, located.local_start, located.local_end
    ):
        return _reject(question, snippet.id, located.quote, "wrong_subject")

    # V3: normalize event date and enforce question recency window
    event_date = _resolve_event_date(ev, snippet, now)
    reference_date = event_date or snippet.fetched_at.date()
    cutoff_date = (now - timedelta(days=question.recency_days)).date()
    if reference_date < cutoff_date:
        return _reject(question, snippet.id, located.quote, "stale")

    # Confidence gate (with fuzzy-match penalty)
    adjusted_confidence = answer.confidence * (FUZZY_CONFIDENCE_FACTOR if located.fuzzy else 1.0)
    if adjusted_confidence < bundle.scoring.min_confidence:
        return _reject(question, snippet.id, located.quote, "below_confidence")

    flags: set[SignalFlag] = set()
    if located.from_title or snippet.meta.get("headline_only"):
        flags.add("headline_only")
    if located.fuzzy:
        flags.add("fuzzy_quote")
    if event_date is None:
        flags.add("undated")

    signal = VerifiedSignal(
        question_id=question.id,
        question_key=question.key,
        question_version=question.version,
        category=question.category,
        polarity=question.polarity,
        document_id=snippet.document_id,
        chunk_id=snippet.chunk_id,
        url=snippet.url,
        source_type=snippet.source_type,
        source_name=snippet.source_name,
        quote=located.quote,
        quote_start=located.doc_start,
        quote_end=located.doc_end,
        summary=ev.summary.strip(),
        strength=ev.strength,
        confidence=round(adjusted_confidence, 4),
        reliability=0.0,
        event_date=event_date,
        published_at=snippet.published_at,
        flags=flags,
        model=model,
        prompt_version=prompt_version,
        fetched_at=snippet.fetched_at,
    )
    return signal.model_copy(update={"reliability": reliability_of(signal, bundle.scoring)})


def _locate_quote(raw_quote: str, snippet: Snippet) -> _LocatedQuote | None:
    body_match = find_quote(raw_quote, snippet.text)
    if body_match is not None:
        return _LocatedQuote(
            quote=snippet.text[body_match.start : body_match.end],
            doc_start=snippet.char_start + body_match.start,
            doc_end=snippet.char_start + body_match.end,
            local_start=body_match.start,
            local_end=body_match.end,
            fuzzy=body_match.fuzzy,
            from_title=False,
        )

    if snippet.title:
        title_match = find_quote(raw_quote, snippet.title)
        if title_match is not None:
            return _LocatedQuote(
                quote=snippet.title[title_match.start : title_match.end],
                doc_start=None,
                doc_end=None,
                local_start=None,
                local_end=None,
                fuzzy=title_match.fuzzy,
                from_title=True,
            )
    return None


def _subject_confirmed(
    snippet: Snippet,
    company: CompanyProfile,
    local_start: int | None,
    local_end: int | None,
) -> bool:
    """Confirm the company is mentioned near the quote on third-party sources."""
    if is_own_source(snippet, company):
        return True
    title_mentions_company = bool(find_mentions(snippet.title or "", company))
    if local_start is None or local_end is None:
        return title_mentions_company
    if mentioned_near(snippet.text, local_start, local_end, company, SUBJECT_WINDOW_CHARS):
        return True
    # Headlines name the subject for the lead paragraph near the start of the document.
    return title_mentions_company and snippet.char_start + local_start <= SUBJECT_WINDOW_CHARS


def _resolve_event_date(ev: Evidence, snippet: Snippet, now: datetime) -> date | None:
    """Take min(LLM event_date, published_at), never allowing a future date."""
    today = now.date()
    published_date = snippet.published_at.date() if snippet.published_at else None
    claimed_date = ev.event_date if ev.event_date is not None and ev.event_date <= today else None
    candidates = [candidate for candidate in (claimed_date, published_date) if candidate is not None]
    return min(min(candidates), today) if candidates else None


def _reject(
    question: QuestionConfig,
    snippet_id: str,
    quote: str,
    reason: RejectReason,
) -> RejectedEvidence:
    return RejectedEvidence(question_id=question.id, snippet_id=snippet_id, quote=quote, reason=reason)
