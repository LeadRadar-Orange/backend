"""Named reporting periods shared by GET /leads (`analyzed_within`) and GET /dashboard (`period`).

Every period starts at a UTC midnight, so daily buckets and the period boundary agree:
today = today 00:00 UTC · week = the last 7 calendar days (today included) · month = the last 30.
"""

from datetime import UTC, datetime, time, timedelta
from typing import Literal

Period = Literal["today", "week", "month"]
PERIOD_DAYS: dict[str, int] = {"today": 1, "week": 7, "month": 30}


def period_since(period: str, now: datetime | None = None) -> datetime:
    """The first instant of the period: UTC midnight `PERIOD_DAYS[period] - 1` days ago."""
    now = now or datetime.now(UTC)
    start_of_today = datetime.combine(now.astimezone(UTC).date(), time.min, tzinfo=UTC)
    return start_of_today - timedelta(days=PERIOD_DAYS[period] - 1)
