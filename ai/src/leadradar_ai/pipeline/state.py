"""LangGraph state schemas kept lightweight for checkpoint persistence.

Only IDs, counters, outcomes, and at most 40 prefiltered snippets per service live in state;
full document texts stay in `AnalysisStore` and are never written to checkpoints.
"""

import operator
from typing import Annotated, Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, Field

from leadradar_ai.contracts import (
    AnalysisInput,
    CompanyProfile,
    LeadScore,
    RunStats,
    ScoreChange,
    ServiceBundle,
    StepError,
)
from leadradar_ai.extraction.extract import ServiceExtraction
from leadradar_ai.retrieval.prefilter import PrefilterResult


class ServiceOutcome(BaseModel):
    """Result summary emitted by one service subgraph back to the company-level graph."""

    service_id: UUID
    status: Literal["done", "failed", "paused"]  # paused = LLM quota exhausted; rerun later
    extraction_skipped: bool = False  # unchanged fingerprint: rescored from stored signals
    score: LeadScore | None = None
    change: ScoreChange | None = None
    llm_calls: int = 0
    llm_cache_hits: int = 0
    signals_verified: int = 0
    evidence_rejected: int = 0
    auto_no: list[str] = Field(default_factory=list)  # str(question.id) answered "no" locally
    final_answers: dict[str, str] = Field(default_factory=dict)  # str(question.id) -> yes|no|unclear


def add_durations(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    """Reducer that sums per-stage durations across company and parallel service steps."""
    merged = dict(left)
    for stage, ms in right.items():
        merged[stage] = merged.get(stage, 0) + ms
    return merged


Outcomes = Annotated[list[ServiceOutcome], operator.add]
Errors = Annotated[list[StepError], operator.add]
Durations = Annotated[dict[str, int], add_durations]


class AnalysisState(TypedDict, total=False):
    input: AnalysisInput
    company: CompanyProfile  # updated after resolve
    documents_by_source: dict[str, int]
    snippets_indexed: int
    outcomes: Outcomes
    errors: Errors
    durations: Durations
    scores: list[LeadScore]
    stats: RunStats


class AnalysisOutput(TypedDict, total=False):
    scores: list[LeadScore]
    stats: RunStats
    errors: Errors
    outcomes: Outcomes


class ServiceState(TypedDict, total=False):
    input: AnalysisInput
    company: CompanyProfile
    service: ServiceBundle
    pre: PrefilterResult
    skip_extraction: bool
    extraction: ServiceExtraction
    signals_verified: int
    evidence_rejected: int
    final_answers: dict[str, str]
    failed: bool
    outcomes: Outcomes
    errors: Errors
    durations: Durations


class ServiceOutput(TypedDict, total=False):
    """Reducer-only channels returned to the parent graph so parallel services never collide."""

    outcomes: Outcomes
    errors: Errors
    durations: Durations
