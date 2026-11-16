from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from leadradar_core.modules.accounts.schemas import CompanyOut
from leadradar_core.modules.leads.trends import TrendKind, TrendOut
from leadradar_core.modules.runs.status import AnalysisStatus
from pydantic import BaseModel, ConfigDict


class ScoreSummary(BaseModel):
    """Scores are JSON numbers (the ORM keeps them as Numeric/Decimal)."""

    model_config = ConfigDict(from_attributes=True)

    priority: float
    tier: str
    fit: float
    intent: float
    risk: float
    disqualified: bool = False
    # one or two AI sentences: why this company, why this score (English). null: not generated yet or failed
    # the grounding check — show why_now instead
    hook: str | None = None
    # the signals the hook relies on (to show its sources)
    hook_signal_ids: list[UUID] = []


class LeadListItem(BaseModel):
    company: CompanyOut
    # null only for a row without a score (see `score`) whose run names no service either
    service_id: UUID | None
    # null: the company is part of the requested run(s) but has no current score yet (analysis in progress
    # or failed) — such rows exist only with ?run_id= / ?run_ids=
    score: ScoreSummary | None
    top_reasons: list[dict[str, Any]] = []
    flags: list[str] = []
    signals_count: int = 0
    new_signals_7d: int = 0
    last_signal_at: date | None = None
    analyzed_at: datetime | None = None
    # trends: active signals of the service folded into kinds (hiring, layoffs, growth...)
    trends: list[TrendOut] = []
    # job postings of the company published in the last 30 days (null: nothing collected)
    jobs_open: int | None = None
    # the current user has an active alert rule scoped to this company
    watched: bool = False
    # where the company's analysis stands: in the requested run(s), else in the run that last analyzed it
    # (null: never part of a run)
    analysis_status: AnalysisStatus | None = None
    # while running: the pipeline stage the company is in (resolving … scoring), for a per-row progress bar
    analysis_stage: str | None = None
    # the run that produced the current score (the latest run in which the company finished with scores)
    run_id: UUID | None = None


class TrendCount(BaseModel):
    kind: TrendKind
    count: int


class LeadsSummary(BaseModel):
    """The Leads start page: how many leads, by tier, what moved this week, what is watched."""

    total: int
    by_tier: dict[str, int]  # hot / warm / cold / disqualified
    new_signals_7d: int
    watched: int
    trends_top: list[TrendCount] = []


class SignalItem(BaseModel):
    id: UUID
    quote: str
    summary: str
    strength: str
    confidence: float
    url: str | None = None
    source_name: str
    source_type: str
    event_date: str | None = None
    flags: list[str] = []
    my_feedback: Literal["correct", "incorrect", "irrelevant"] | None = None
    # the trend the signal belongs to (hiring, layoffs...); null when its category carries no trend
    trend_kind: TrendKind | None = None


class QuestionSignals(BaseModel):
    question: dict[str, Any]
    strength: float
    points: float
    signals: list[SignalItem] = []


class LeadDetail(BaseModel):
    company: CompanyOut
    service: dict[str, Any]
    score: dict[str, Any]
    signals_by_question: list[QuestionSignals] = []
    # active questions of the service with no active evidence for this company
    questions_without_evidence: list[dict[str, Any]] = []
    # the current user's verdict on the lead for this service
    my_feedback: Literal["good_fit", "bad_fit"] | None = None
    decision_makers: list[str] = []
    history: list[dict[str, Any]] = []
    sources_summary: dict[str, int] = {}
    trends: list[TrendOut] = []
    jobs_open: int | None = None
    watched: bool = False
