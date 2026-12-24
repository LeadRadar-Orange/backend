"""GET /dashboard: the sales start page in six queries, all from existing tables.

1. companies (total, analyzed in the period)          core.company
2. runs in the period and the ones running now        core.analysis_run
3. the ten newest runs                                core.analysis_run
4. current lead scores by tier                        core.lead_score
5. one row per day and kind: analyzed companies       core.run_event (stage company, status done)
   signals found, leads that became hot               core.signal, core.domain_event (lead.tier_changed)
6. notifications, CRM pushes, outreach drafts, LLM    core.notification, core.domain_event (crm.pushed),
   calls                                              core.outreach_job, core.llm_call

`service_id` narrows what is service-specific: lead tiers, signals, hot leads, notifications, CRM pushes and
outreach drafts. Companies, runs and LLM calls are org-wide.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from leadradar_auth.dependencies import get_current_principal
from leadradar_auth.schemas import Principal
from leadradar_core.db.session import get_db_session
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.activity.events import CRM_PUSHED, LEAD_TIER_CHANGED
from leadradar_core.modules.activity.models import DomainEvent
from leadradar_core.modules.alerts.models import Notification
from leadradar_core.modules.config.models import Service
from leadradar_core.modules.dashboard.schemas import (
    DashboardDay,
    DashboardLeads,
    DashboardLLM,
    DashboardOut,
    DashboardRuns,
)
from leadradar_core.modules.intelligence.models import Signal
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.modules.meta.models import LLMCall
from leadradar_core.modules.outreach.models import OutreachJob
from leadradar_core.modules.runs.models import RUN_ACTIVE_STATUSES, AnalysisRun, RunEvent
from leadradar_core.modules.runs.schemas import RunOut
from leadradar_core.modules.runs.status import COMPANY_OUTCOME_STAGE
from leadradar_core.utils.periods import PERIOD_DAYS, Period, period_since
from sqlalchemy import Date, cast, func, literal, select, text, union_all
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

RECENT_RUNS = 10
TIERS = ("hot", "warm", "cold", "disqualified")
LLM_RATE_LIMITED = ("rate_limited",)  # ai.LLMCallStatus


def _day(column: Any):
    """Calendar day (UTC) of a timestamp, whatever the session time zone."""
    # the zone is inlined: a bound parameter would make SELECT and GROUP BY two different expressions
    return cast(func.timezone(text("'UTC'"), column), Date)


def _count(condition: Any = None):
    return func.count().filter(condition) if condition is not None else func.count()


@router.get("", response_model=DashboardOut)
async def get_dashboard(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    service_id: Annotated[UUID | None, Query()] = None,
    period: Annotated[Period, Query(description="today, week (7 days) or month (30 days)")] = "week",
) -> DashboardOut:
    org_id = principal.org_id
    if service_id is not None:
        exists = await session.scalar(
            select(Service.id).where(Service.id == service_id, Service.org_id == org_id)
        )
        if exists is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")
    since = period_since(period)
    service_text = str(service_id) if service_id is not None else None

    # 1. companies
    companies_total, companies_analyzed = (
        await session.execute(
            select(_count(), _count(Company.last_analyzed_at >= since)).where(Company.org_id == org_id)
        )
    ).one()

    # 2. runs
    in_period = AnalysisRun.created_at >= since
    runs_total, runs_succeeded, runs_failed, runs_running = (
        await session.execute(
            select(
                _count(in_period),
                _count(in_period & (AnalysisRun.status == "succeeded")),
                _count(in_period & (AnalysisRun.status == "failed")),
                _count(AnalysisRun.status.in_(RUN_ACTIVE_STATUSES)),
            ).where(AnalysisRun.org_id == org_id)
        )
    ).one()

    # 3. recent runs
    recent = (
        (
            await session.execute(
                select(AnalysisRun)
                .where(AnalysisRun.org_id == org_id)
                .order_by(AnalysisRun.created_at.desc(), AnalysisRun.id)
                .limit(RECENT_RUNS)
            )
        )
        .scalars()
        .all()
    )

    # 4. current lead scores by tier
    tiers_stmt = select(*(_count(LeadScore.tier == t) for t in TIERS)).where(
        LeadScore.org_id == org_id, LeadScore.is_current.is_(True)
    )
    if service_id is not None:
        tiers_stmt = tiers_stmt.where(LeadScore.service_id == service_id)
    by_tier = dict(zip(TIERS, (await session.execute(tiers_stmt)).one(), strict=True))

    # 5. daily: analyzed companies, signals found, leads that became hot
    analyzed_daily = (
        select(literal("analyzed").label("kind"), _day(RunEvent.created_at).label("day"), _count())
        .where(
            RunEvent.org_id == org_id,
            RunEvent.stage == COMPANY_OUTCOME_STAGE,
            RunEvent.status == "done",
            RunEvent.created_at >= since,
        )
        .group_by(_day(RunEvent.created_at))
    )
    signals_daily = select(
        literal("signals").label("kind"), _day(Signal.detected_at).label("day"), _count()
    ).where(Signal.org_id == org_id, Signal.detected_at >= since)
    if service_id is not None:
        signals_daily = signals_daily.where(Signal.service_id == service_id)
    signals_daily = signals_daily.group_by(_day(Signal.detected_at))
    hot_daily = select(
        literal("hot").label("kind"), _day(DomainEvent.created_at).label("day"), _count()
    ).where(
        DomainEvent.org_id == org_id,
        DomainEvent.type == LEAD_TIER_CHANGED,
        DomainEvent.payload["tier_after"].astext == "hot",
        DomainEvent.created_at >= since,
    )
    if service_text is not None:
        hot_daily = hot_daily.where(DomainEvent.payload["service_id"].astext == service_text)
    hot_daily = hot_daily.group_by(_day(DomainEvent.created_at))
    daily_rows = (await session.execute(union_all(analyzed_daily, signals_daily, hot_daily))).all()
    days = [since.date() + timedelta(days=i) for i in range(PERIOD_DAYS[period])]
    today = datetime.now(UTC).date()
    daily: dict[date, DashboardDay] = {d: DashboardDay(date=d) for d in days if d <= today}
    for kind, day, count in daily_rows:
        if day in daily:
            setattr(daily[day], kind, count)

    # 6. notifications, CRM pushes, outreach drafts, LLM calls
    notifications = select(_count()).where(Notification.org_id == org_id, Notification.created_at >= since)
    pushed = select(_count()).where(
        DomainEvent.org_id == org_id, DomainEvent.type == CRM_PUSHED, DomainEvent.created_at >= since
    )
    outreach = select(_count()).where(OutreachJob.org_id == org_id, OutreachJob.created_at >= since)
    if service_id is not None:
        notifications = notifications.where(Notification.service_id == service_id)
        pushed = pushed.where(DomainEvent.payload["service_id"].astext == service_text)
        outreach = outreach.where(OutreachJob.service_id == service_id)
    llm = select(
        _count(),
        _count(LLMCall.cache_hit.is_(True)),
        _count(LLMCall.status.in_(LLM_RATE_LIMITED)),
    ).where(LLMCall.org_id == org_id, LLMCall.created_at >= since)
    notifications_sent, hubspot_pushed, outreach_drafts, llm_calls, llm_cache_hits, llm_rate_limited = (
        await session.execute(
            select(
                notifications.scalar_subquery(),
                pushed.scalar_subquery(),
                outreach.scalar_subquery(),
                *(llm.subquery("llm").c),
            )
        )
    ).one()

    return DashboardOut(
        period=period,
        since=since,
        companies_total=companies_total,
        companies_analyzed=companies_analyzed,
        runs=DashboardRuns(
            total=runs_total, succeeded=runs_succeeded, failed=runs_failed, running=runs_running
        ),
        leads=DashboardLeads(**by_tier, new_hot=sum(d.hot for d in daily.values())),
        signals_found=sum(d.signals for d in daily.values()),
        notifications_sent=notifications_sent,
        hubspot_pushed=hubspot_pushed,
        outreach_drafts=outreach_drafts,
        llm=DashboardLLM(calls=llm_calls, cache_hits=llm_cache_hits, rate_limited=llm_rate_limited),
        recent_runs=[RunOut.model_validate(r) for r in recent],
        daily=list(daily.values()),
    )
