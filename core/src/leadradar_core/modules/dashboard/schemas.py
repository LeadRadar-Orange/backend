from datetime import date, datetime

from leadradar_core.modules.runs.schemas import RunOut
from leadradar_core.utils.periods import Period
from pydantic import BaseModel


class DashboardRuns(BaseModel):
    total: int = 0  # runs created in the period
    succeeded: int = 0
    failed: int = 0
    running: int = 0  # queued or running right now, whenever they were created


class DashboardLeads(BaseModel):
    """Current lead scores by tier (for the service when given) and the leads that became hot in the period."""

    hot: int = 0
    warm: int = 0
    cold: int = 0
    disqualified: int = 0
    new_hot: int = 0


class DashboardLLM(BaseModel):
    calls: int = 0
    cache_hits: int = 0
    rate_limited: int = 0


class DashboardDay(BaseModel):
    date: date
    analyzed: int = 0  # companies whose analysis finished that day (run_event company/done)
    signals: int = 0  # signals detected that day
    hot: int = 0  # leads that became hot that day


class DashboardOut(BaseModel):
    period: Period
    since: datetime
    companies_total: int
    companies_analyzed: int  # companies last analyzed in the period
    runs: DashboardRuns
    leads: DashboardLeads
    signals_found: int
    notifications_sent: int
    hubspot_pushed: int
    outreach_drafts: int
    llm: DashboardLLM
    recent_runs: list[RunOut]
    daily: list[DashboardDay]  # one entry per calendar day of the period, oldest first
