"""Where a company stands in its analysis, derived from run_event rows (SPEC core §1.4.2: the status of a
company in a run is its last run_event) and from run membership (`analysis_run.params.company_ids`).

Used by GET /companies (`last_run_id`, `last_run_status`) and GET /leads (`analysis_status`, `run_id`), inside
their list queries: every helper here is either a pure function of a row or a subquery joined to the list.

Company outcome events (stage "company"): done / failed / paused / cancelled, and "resuming" written by the
scheduler when a paused company is re-queued. Any other stage with a company id is a graph stage in progress.
"""

from typing import Any, Literal
from uuid import UUID

from leadradar_core.modules.runs.models import RUN_ACTIVE_STATUSES, AnalysisRun, RunEvent
from sqlalchemy import Uuid, cast, func, select, true
from sqlalchemy.dialects.postgresql import distinct_on

# GET /leads: LeadListItem.analysis_status
AnalysisStatus = Literal["queued", "running", "done", "failed", "paused"]
# GET /companies: CompanyOut.last_run_status
LastRunStatus = Literal["running", "succeeded", "failed", "paused"]

ANALYSIS_IN_PROGRESS = ("queued", "running")
COMPANY_OUTCOME_STAGE = "company"
# a cancelled company never produced a score: for the sales UI that is a failed analysis
_COMPANY_OUTCOMES: dict[str, AnalysisStatus] = {
    "done": "done",
    "failed": "failed",
    "paused": "paused",
    "cancelled": "failed",
    "resuming": "running",
}
_LAST_RUN: dict[AnalysisStatus, LastRunStatus] = {
    "queued": "running",
    "running": "running",
    "done": "succeeded",
    "failed": "failed",
    "paused": "paused",
}


def analysis_status(
    event_stage: str | None, event_status: str | None, run_status: str | None
) -> AnalysisStatus | None:
    """Status of a company in a run from its latest run_event there (`event_stage` None: no event yet) and the
    run's own status. No event in an active run: queued; no event in a finished run: it never got analyzed."""
    if event_stage is None:
        if run_status is None:
            return None
        return "queued" if run_status in RUN_ACTIVE_STATUSES else "failed"
    if event_stage == COMPANY_OUTCOME_STAGE:
        return _COMPANY_OUTCOMES.get(event_status or "", "failed")
    return "running" if run_status in RUN_ACTIVE_STATUSES else "failed"


def last_run_status(status: AnalysisStatus | None) -> LastRunStatus | None:
    return None if status is None else _LAST_RUN[status]


def company_run_state(
    event_run_id: UUID | None,
    event_stage: str | None,
    event_status: str | None,
    event_run_status: str | None,
    member_run_id: UUID | None,
    member_run_status: str | None,
) -> tuple[UUID | None, AnalysisStatus | None]:
    """(run, status) of a company from its latest event (`latest_company_event`) and its newest run by
    membership (`run_members`): a queued or running run the company has no event in yet wins (the company
    waits for its turn there); otherwise the run of the latest event; a finished run without any event
    never analyzed the company. `in_progress_expr` is the same rule in SQL."""
    if (
        member_run_id is not None
        and member_run_id != event_run_id
        and member_run_status in RUN_ACTIVE_STATUSES
    ):
        return member_run_id, "queued"
    if event_run_id is None:
        return (member_run_id, "failed") if member_run_id is not None else (None, None)
    return event_run_id, analysis_status(event_stage, event_status, event_run_status)


def latest_company_event(org_id: UUID, run_ids: list[UUID] | None = None):
    """Subquery: the latest run_event of every company (in `run_ids` when given, else in any run)."""
    stmt = select(
        RunEvent.company_id,
        RunEvent.run_id,
        RunEvent.stage,
        RunEvent.status,
        RunEvent.id.label("event_id"),
    ).where(RunEvent.org_id == org_id, RunEvent.company_id.is_not(None))
    if run_ids is not None:
        stmt = stmt.where(RunEvent.run_id.in_(run_ids))
    return (
        stmt.ext(distinct_on(RunEvent.company_id))
        .order_by(RunEvent.company_id, RunEvent.id.desc())
        .subquery("company_event")
    )


def latest_scored_event(org_id: UUID):
    """Subquery: the run of the latest company outcome that produced scores (done or paused)."""
    return (
        select(RunEvent.company_id, RunEvent.run_id)
        .where(
            RunEvent.org_id == org_id,
            RunEvent.company_id.is_not(None),
            RunEvent.stage == COMPANY_OUTCOME_STAGE,
            RunEvent.status.in_(("done", "paused")),
        )
        .ext(distinct_on(RunEvent.company_id))
        .order_by(RunEvent.company_id, RunEvent.id.desc())
        .subquery("scored_event")
    )


def run_members(org_id: UUID, run_ids: list[UUID] | None = None, *, active_only: bool = False):
    """Subquery: one row per company named in `analysis_run.params.company_ids` — its newest run among
    `run_ids` (all runs when None; only queued/running ones with `active_only`) and that run's status."""
    member = func.jsonb_array_elements_text(AnalysisRun.params["company_ids"]).table_valued("value")
    stmt = (
        select(
            cast(member.c.value, Uuid).label("company_id"),
            AnalysisRun.id.label("run_id"),
            AnalysisRun.status.label("run_status"),
            AnalysisRun.created_at.label("run_created_at"),
            # the run's first service: the service of a row that has no score yet (GET /leads?run_id=)
            cast(AnalysisRun.params["service_ids"][0].astext, Uuid).label("first_service_id"),
        )
        .select_from(AnalysisRun)
        .join(member, true())
        .where(AnalysisRun.org_id == org_id)
    )
    if run_ids is not None:
        stmt = stmt.where(AnalysisRun.id.in_(run_ids))
    if active_only:
        stmt = stmt.where(AnalysisRun.status.in_(RUN_ACTIVE_STATUSES))
    return (
        stmt.ext(distinct_on(cast(member.c.value, Uuid)))
        .order_by(cast(member.c.value, Uuid), AnalysisRun.created_at.desc(), AnalysisRun.id)
        .subquery("run_member")
    )


def in_progress_expr(event: Any, event_run: Any, member: Any):
    """SQL: `company_run_state(...)` of the row is queued or running (ORDER BY: unfinished rows first).
    `event`: `latest_company_event(...)`, `event_run`: the AnalysisRun alias joined on its run_id,
    `member`: `run_members(...)`."""
    queued_in_newer_run = (
        member.c.run_id.is_not(None)
        & (event.c.run_id.is_(None) | (event.c.run_id != member.c.run_id))
        & member.c.run_status.in_(RUN_ACTIVE_STATUSES)
    )
    running_stage = (event.c.stage != COMPANY_OUTCOME_STAGE) & event_run.status.in_(RUN_ACTIVE_STATUSES)
    resuming = (event.c.stage == COMPANY_OUTCOME_STAGE) & (event.c.status == "resuming")
    return queued_in_newer_run | running_stage | resuming
