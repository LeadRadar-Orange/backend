"""The simplified sales flow: companies filtered by lead state → analyze → leads scoped to the run → dashboard.

GET /companies (lead_state, service_id, analyzed_within_days, never_analyzed, country, industry, sort and the
lead_state / current_tier / current_priority / last_run_* fields), GET /leads (run_id, run_ids, analyzed_since,
analyzed_within, analysis_status, run_id, score null for unscored rows, unfinished rows first), GET /runs
(status, since, company_ids, duration_ms) and GET /dashboard. Real database, no LLM, no network.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from _lead_fixtures import ensure_service, headers, seed_lead
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.activity.events import CRM_PUSHED, LEAD_TIER_CHANGED, emit_event
from leadradar_core.modules.alerts.models import Notification
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.modules.meta.models import LLMCall
from leadradar_core.modules.outreach.models import OutreachJob
from leadradar_core.modules.runs import events
from leadradar_core.modules.runs import service as runs_service
from leadradar_core.modules.runs.models import AnalysisRun
from leadradar_core.modules.runs.status import analysis_status, company_run_state, last_run_status
from leadradar_core.settings import settings
from leadradar_core.utils.periods import period_since
from sqlalchemy import event, update

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def org_id() -> UUID:
    return uuid4()


@pytest.fixture
def enqueued(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    async def fake_enqueue(run_id, company_ids, service_ids, mode):
        calls.append((run_id, company_ids, service_ids, mode))
        return len(company_ids)

    monkeypatch.setattr(runs_service, "enqueue_analysis", fake_enqueue)
    return calls


@contextmanager
def count_queries() -> Iterator[list[str]]:
    statements: list[str] = []

    def listener(conn, cursor, statement, *args):
        # The per-request user check and per-transaction RLS setup are not part of the endpoint's queries.
        if (
            "auth.user_account" not in statement
            and "set_config" not in statement
            and not statement.startswith("SET LOCAL ROLE ")
        ):
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", listener)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)


# --- seeding ------------------------------------------------------------------------------------


async def seed_company(org_id: UUID, name: str, **fields: Any) -> UUID:
    async with async_session_factory() as session, session.begin():
        company = Company(org_id=org_id, name=name, domain=f"{uuid4().hex[:10]}.example", **fields)
        session.add(company)
        await session.flush()
        return company.id


async def set_analyzed(company_id: UUID, when: datetime | None) -> None:
    async with async_session_factory() as session, session.begin():
        await session.execute(update(Company).where(Company.id == company_id).values(last_analyzed_at=when))


async def set_tier(company_id: UUID, tier: str) -> None:
    async with async_session_factory() as session, session.begin():
        await session.execute(
            update(LeadScore)
            .where(LeadScore.company_id == company_id, LeadScore.is_current.is_(True))
            .values(tier=tier)
        )


async def seed_run(
    org_id: UUID,
    company_ids: list[UUID],
    status: str = "running",
    *,
    service_ids: list[UUID] | None = None,
    created_at: datetime | None = None,
    finished_at: datetime | None = None,
    started_at: datetime | None = None,
) -> UUID:
    async with async_session_factory() as session, session.begin():
        run = AnalysisRun(
            org_id=org_id,
            kind="analyze",
            status=status,
            params={
                "company_ids": [str(c) for c in company_ids],
                "service_ids": [str(s) for s in service_ids or []],
                "mode": "incremental",
            },
            progress={"done": 0, "total": len(company_ids), "failed": 0, "paused": 0},
            created_at=created_at or NOW,
            started_at=started_at,
            finished_at=finished_at,
        )
        session.add(run)
        await session.flush()
        return run.id


async def add_event(
    org_id: UUID, run_id: UUID, company_id: UUID | None, stage: str, status: str, created_at=None
) -> None:
    async with async_session_factory() as session, session.begin():
        row = await events.add_event(
            session,
            org_id=org_id,
            run_id=run_id,
            company_id=company_id,
            stage=stage,
            status=status,
            payload={"company_id": str(company_id), "status": status},
        )
        if created_at is not None:
            row.created_at = created_at


async def names(client: httpx.AsyncClient, url: str, org_id: UUID, **params: Any) -> list[str]:
    res = await client.get(url, params=params, headers=headers(org_id, "sales"))
    assert res.status_code == 200, res.text
    body = res.json()
    items = body["items"] if isinstance(body, dict) else body
    return [(i["company"]["name"] if "company" in i else i["name"]) for i in items]


# --- GET /companies -----------------------------------------------------------------------------


async def test_companies_lead_state_filters_and_fields(org_id, client):
    service_id = await ensure_service(org_id)
    fresh = await seed_lead(org_id, service_id=service_id, name="Fresh Lead")
    await set_analyzed(fresh.company_id, NOW - timedelta(days=1))
    stale = await seed_lead(org_id, service_id=service_id, name="Stale Lead", country="FR")
    await set_analyzed(stale.company_id, NOW - timedelta(days=10))
    never = await seed_company(org_id, "Never Analyzed", country_code="NL", industry_ids=["banking"])
    h = headers(org_id, "sales")
    url = "/api/v1/companies"

    assert await names(client, url, org_id, lead_state="lead") == ["Fresh Lead"]
    assert await names(client, url, org_id, lead_state="stale") == ["Stale Lead"]
    assert await names(client, url, org_id, lead_state="not_lead") == ["Never Analyzed"]
    # the staleness threshold is a parameter
    assert set(await names(client, url, org_id, lead_state="lead", stale_days=30)) == {
        "Fresh Lead",
        "Stale Lead",
    }
    # for another service nobody is a lead
    other_service = await ensure_service(org_id, "cybersecurity")
    assert await names(client, url, org_id, lead_state="lead", service_id=str(other_service)) == []
    assert len(await names(client, url, org_id, lead_state="not_lead", service_id=str(other_service))) == 3

    assert await names(client, url, org_id, analyzed_within_days=3) == ["Fresh Lead"]
    assert await names(client, url, org_id, never_analyzed="true") == ["Never Analyzed"]
    assert set(await names(client, url, org_id, never_analyzed="false")) == {"Fresh Lead", "Stale Lead"}
    assert set(await names(client, url, org_id, country="fr,nl")) == {"Stale Lead", "Never Analyzed"}
    assert await names(client, url, org_id, industry="banking") == ["Never Analyzed"]
    assert await names(client, url, org_id, sort="name") == ["Fresh Lead", "Never Analyzed", "Stale Lead"]
    assert await names(client, url, org_id, sort="last_analyzed_at:desc") == [
        "Fresh Lead",
        "Stale Lead",
        "Never Analyzed",  # nulls last
    ]
    assert await names(client, url, org_id, sort="last_analyzed_at:asc") == [
        "Stale Lead",
        "Fresh Lead",
        "Never Analyzed",
    ]

    with count_queries() as statements:
        res = await client.get(url, headers=h)
    assert res.status_code == 200 and len(statements) <= 3
    items = {i["name"]: i for i in res.json()["items"]}
    assert items["Fresh Lead"]["lead_state"] == "lead"
    assert items["Fresh Lead"]["current_tier"] in ("hot", "warm", "cold")
    assert isinstance(items["Fresh Lead"]["current_priority"], (int, float))
    assert items["Stale Lead"]["lead_state"] == "stale"
    assert items["Never Analyzed"] == {
        **items["Never Analyzed"],
        "lead_state": "not_lead",
        "current_tier": None,
        "current_priority": None,
        "last_run_id": None,
        "last_run_status": None,
    }
    assert str(never) == items["Never Analyzed"]["id"]


async def test_companies_last_run(org_id, client):
    service_id = await ensure_service(org_id)
    done = await seed_lead(org_id, service_id=service_id, name="Done Co")
    failed = await seed_lead(org_id, service_id=service_id, name="Failed Co")
    paused = await seed_lead(org_id, service_id=service_id, name="Paused Co")
    queued = await seed_company(org_id, "Queued Co")
    running = await seed_company(org_id, "Running Co")
    ids = [done.company_id, failed.company_id, paused.company_id, queued, running]
    old_run = await seed_run(org_id, ids, "succeeded", created_at=NOW - timedelta(days=1))
    for company_id in ids:
        await add_event(org_id, old_run, company_id, "company", "done")
    run_id = await seed_run(org_id, ids, "running")
    await add_event(org_id, run_id, done.company_id, "company", "done")
    await add_event(org_id, run_id, failed.company_id, "company", "failed")
    await add_event(org_id, run_id, paused.company_id, "company", "paused")
    await add_event(org_id, run_id, running, "collecting", "started")

    res = await client.get("/api/v1/companies", headers=headers(org_id, "sales"))
    assert res.status_code == 200, res.text
    items = {i["name"]: i for i in res.json()["items"]}
    assert {n: i["last_run_status"] for n, i in items.items()} == {
        "Done Co": "succeeded",
        "Failed Co": "failed",
        "Paused Co": "paused",
        "Queued Co": "running",  # no event yet in the running run: waiting for its turn there
        "Running Co": "running",
    }
    assert {i["last_run_id"] for i in items.values()} == {str(run_id)}


def test_run_state_rules() -> None:
    assert analysis_status(None, None, None) is None
    assert analysis_status(None, None, "queued") == "queued"
    assert analysis_status(None, None, "cancelled") == "failed"
    assert analysis_status("collecting", "started", "running") == "running"
    assert analysis_status("collecting", "started", "cancelled") == "failed"
    assert analysis_status("company", "done", "succeeded") == "done"
    assert analysis_status("company", "cancelled", "cancelled") == "failed"
    assert analysis_status("company", "resuming", "queued") == "running"
    assert last_run_status("done") == "succeeded" and last_run_status(None) is None
    new_run, old_run = uuid4(), uuid4()
    # a newer active run the company has no event in yet wins over the finished old one
    assert company_run_state(old_run, "company", "done", "succeeded", new_run, "queued") == (
        new_run,
        "queued",
    )
    # a newer finished run without any event for the company: it never got analyzed there
    assert company_run_state(None, None, None, None, new_run, "cancelled") == (new_run, "failed")
    assert company_run_state(old_run, "company", "done", "succeeded", old_run, "running") == (old_run, "done")
    assert company_run_state(None, None, None, None, None, None) == (None, None)


# --- GET /leads ---------------------------------------------------------------------------------


async def test_leads_scoped_to_a_run(org_id, client):
    service_id = await ensure_service(org_id)
    scored = await seed_lead(org_id, service_id=service_id, name="Scored Co")
    outside = await seed_lead(org_id, service_id=service_id, name="Outside Co")
    queued = await seed_company(org_id, "Queued Co")
    running = await seed_company(org_id, "Running Co")
    failed = await seed_company(org_id, "Failed Co")
    members = [scored.company_id, queued, running, failed]
    earlier = await seed_run(org_id, [scored.company_id], "succeeded", created_at=NOW - timedelta(days=2))
    await add_event(org_id, earlier, scored.company_id, "company", "done")
    run_id = await seed_run(org_id, members, "running", service_ids=[service_id])
    await add_event(org_id, run_id, scored.company_id, "company", "done")
    await add_event(org_id, run_id, running, "collecting", "started")
    await add_event(org_id, run_id, failed, "company", "failed")
    h = headers(org_id, "sales")

    with count_queries() as statements:
        res = await client.get("/api/v1/leads", params={"run_id": str(run_id)}, headers=h)
    assert res.status_code == 200, res.text
    assert len(statements) <= 4
    body = res.json()
    assert body["total"] == 4
    rows = body["items"]
    # unfinished first (queued / running), then by priority
    assert [r["company"]["name"] for r in rows][:2] == ["Queued Co", "Running Co"]
    assert {r["company"]["name"]: r["analysis_status"] for r in rows} == {
        "Queued Co": "queued",
        "Running Co": "running",
        "Scored Co": "done",
        "Failed Co": "failed",
    }
    by_name = {r["company"]["name"]: r for r in rows}
    # the stage in progress, for the row's progress bar; only while running
    assert {name: row["analysis_stage"] for name, row in by_name.items()} == {
        "Queued Co": None,
        "Running Co": "collecting",
        "Scored Co": None,
        "Failed Co": None,
    }
    assert by_name["Queued Co"]["score"] is None and by_name["Queued Co"]["run_id"] is None
    assert by_name["Queued Co"]["service_id"] == str(service_id)  # from the run's services
    assert by_name["Queued Co"]["signals_count"] == 0 and by_name["Queued Co"]["flags"] == []
    assert by_name["Scored Co"]["score"]["priority"] is not None
    assert by_name["Scored Co"]["run_id"] == str(run_id)
    assert "Outside Co" not in by_name

    # tier / priority filters only ever match scored rows
    scored_only = await client.get(
        "/api/v1/leads", params={"run_id": str(run_id), "tier": "hot,warm,cold"}, headers=h
    )
    assert [r["company"]["name"] for r in scored_only.json()["items"]] == ["Scored Co"]

    # run_ids: the last N runs, repeated or comma-separated, merged with run_id
    both = await client.get("/api/v1/leads", params={"run_ids": f"{earlier},{run_id}"}, headers=h)
    assert both.json()["total"] == 4
    only_earlier = await client.get("/api/v1/leads", params=[("run_ids", str(earlier))], headers=h)
    assert [r["company"]["name"] for r in only_earlier.json()["items"]] == ["Scored Co"]
    assert only_earlier.json()["items"][0]["analysis_status"] == "done"

    # without a run: current scores only, status from the company's last run
    plain = await client.get("/api/v1/leads", headers=h)
    plain_rows = {r["company"]["name"]: r for r in plain.json()["items"]}
    assert set(plain_rows) == {"Scored Co", "Outside Co"}
    assert plain_rows["Scored Co"]["analysis_status"] == "done"
    assert plain_rows["Scored Co"]["run_id"] == str(run_id)
    assert plain_rows["Outside Co"]["analysis_status"] is None
    assert plain_rows["Outside Co"]["run_id"] is None

    assert (await client.get("/api/v1/leads", params={"run_id": str(uuid4())}, headers=h)).status_code == 404
    assert (await client.get("/api/v1/leads", params={"run_ids": "nope"}, headers=h)).status_code == 422
    assert str(outside.company_id)  # seeded, only used as the negative case

    # the CSV export accepts the same scope; unscored rows have empty score columns
    csv_res = await client.get("/api/v1/leads/export.csv", params={"run_id": str(run_id)}, headers=h)
    assert csv_res.status_code == 200
    assert "Queued Co" in csv_res.text and "Scored Co" in csv_res.text


async def test_leads_analyzed_since_and_within(org_id, client):
    service_id = await ensure_service(org_id)
    today = await seed_lead(org_id, service_id=service_id, name="Today Co")
    await set_analyzed(today.company_id, NOW - timedelta(minutes=1))
    last_week = await seed_lead(org_id, service_id=service_id, name="Week Co")
    await set_analyzed(last_week.company_id, NOW - timedelta(days=3))
    old = await seed_lead(org_id, service_id=service_id, name="Old Co")
    await set_analyzed(old.company_id, NOW - timedelta(days=20))
    await seed_lead(org_id, service_id=service_id, name="Unknown Co")
    url = "/api/v1/leads"

    assert set(await names(client, url, org_id, analyzed_within="today")) <= {"Today Co", "Week Co"}
    assert "Today Co" in await names(client, url, org_id, analyzed_within="today")
    assert set(await names(client, url, org_id, analyzed_within="week")) == {"Today Co", "Week Co"}
    assert set(await names(client, url, org_id, analyzed_within="month")) == {"Today Co", "Week Co", "Old Co"}
    since = (NOW - timedelta(days=5)).isoformat()
    assert set(await names(client, url, org_id, analyzed_since=since)) == {"Today Co", "Week Co"}
    # both given: the later boundary applies
    assert set(await names(client, url, org_id, analyzed_since=since, analyzed_within="today")) <= {
        "Today Co",
        "Week Co",
    }
    res = await client.get(url, params={"analyzed_within": "year"}, headers=headers(org_id, "sales"))
    assert res.status_code == 422


# --- runs ---------------------------------------------------------------------------------------


async def test_runs_list_filters_and_derived_fields(org_id, client, enqueued):
    company_id = await seed_company(org_id, "Acme")
    h = headers(org_id)
    created = await client.post("/api/v1/runs", json={"company_ids": [str(company_id)]}, headers=h)
    assert created.status_code == 201, created.text
    run = created.json()
    assert run["id"] and run["company_ids"] == [str(company_id)] and run["duration_ms"] is None
    assert run["progress"] == {"done": 0, "total": 1, "failed": 0, "paused": 0}

    got = (await client.get(f"/api/v1/runs/{run['id']}", headers=h)).json()
    assert set(got["progress"]) == {"total", "done", "failed", "paused"}
    assert got["company_ids"] == [str(company_id)]

    finished = await seed_run(
        org_id,
        [company_id],
        "succeeded",
        created_at=NOW - timedelta(days=3),
        started_at=NOW - timedelta(days=3),
        finished_at=NOW - timedelta(days=3) + timedelta(seconds=90),
    )
    never_started = await seed_run(
        org_id,
        [company_id],
        "cancelled",
        created_at=NOW - timedelta(days=1),
        finished_at=NOW - timedelta(days=1) + timedelta(milliseconds=250),
    )

    runs = (await client.get("/api/v1/runs", headers=h)).json()
    assert [r["id"] for r in runs] == [run["id"], str(never_started), str(finished)]  # newest first
    by_id = {r["id"]: r for r in runs}
    assert by_id[str(finished)]["duration_ms"] == 90_000
    assert by_id[str(never_started)]["duration_ms"] == 250  # from created_at when it never started

    queued = (await client.get("/api/v1/runs", params={"status": "queued"}, headers=h)).json()
    assert [r["id"] for r in queued] == [run["id"]]
    ended = await client.get(
        "/api/v1/runs", params=[("status", "succeeded"), ("status", "cancelled")], headers=h
    )
    assert [r["id"] for r in ended.json()] == [str(never_started), str(finished)]
    recent = await client.get(
        "/api/v1/runs", params={"since": (NOW - timedelta(days=2)).isoformat()}, headers=h
    )
    assert [r["id"] for r in recent.json()] == [run["id"], str(never_started)]
    limited = await client.get("/api/v1/runs", params={"limit": 1}, headers=h)
    assert [r["id"] for r in limited.json()] == [run["id"]]


# --- GET /dashboard -----------------------------------------------------------------------------


async def test_dashboard(org_id, client):
    service_id = await ensure_service(org_id)
    other_service = await ensure_service(org_id, "cybersecurity")
    hot = await seed_lead(org_id, service_id=service_id, name="Hot Co", detected_days_ago=1)
    await set_tier(hot.company_id, "hot")
    await set_analyzed(hot.company_id, NOW - timedelta(hours=1))
    warm = await seed_lead(org_id, service_id=service_id, name="Warm Co", detected_days_ago=20)
    await set_tier(warm.company_id, "warm")
    await set_analyzed(warm.company_id, NOW - timedelta(days=20))
    other = await seed_lead(org_id, service_id=other_service, name="Other Co", signals=())
    await set_tier(other.company_id, "hot")
    await seed_company(org_id, "Plain Co")

    running = await seed_run(org_id, [hot.company_id], "running")
    ok = await seed_run(
        org_id, [hot.company_id, warm.company_id], "succeeded", created_at=NOW - timedelta(days=2)
    )
    await seed_run(org_id, [warm.company_id], "failed", created_at=NOW - timedelta(days=3))
    await seed_run(org_id, [warm.company_id], "succeeded", created_at=NOW - timedelta(days=40))
    await add_event(org_id, ok, hot.company_id, "company", "done", created_at=NOW - timedelta(days=2))
    await add_event(org_id, ok, warm.company_id, "company", "done", created_at=NOW - timedelta(days=2))
    await add_event(org_id, ok, warm.company_id, "company", "failed", created_at=NOW - timedelta(days=2))
    await add_event(org_id, running, hot.company_id, "company", "done", created_at=NOW - timedelta(days=40))

    async with async_session_factory() as session, session.begin():
        for days_ago, tier, service in (
            (1, "hot", service_id),
            (2, "warm", service_id),
            (1, "hot", other_service),
        ):
            ev = emit_event(
                session,
                org_id,
                LEAD_TIER_CHANGED,
                {"company_id": str(hot.company_id), "service_id": str(service), "tier_after": tier},
            )
            ev.created_at = NOW - timedelta(days=days_ago)
        stale = emit_event(
            session, org_id, LEAD_TIER_CHANGED, {"service_id": str(service_id), "tier_after": "hot"}
        )
        stale.created_at = NOW - timedelta(days=40)
        pushed = emit_event(
            session, org_id, CRM_PUSHED, {"company_id": str(hot.company_id), "service_id": str(service_id)}
        )
        pushed.created_at = NOW - timedelta(days=1)
        session.add(
            Notification(
                org_id=org_id,
                user_id=org_id,
                company_id=hot.company_id,
                service_id=service_id,
                kind="signal",
                title="t",
                body="b",
                url="/leads",
            )
        )
        session.add(
            Notification(
                org_id=org_id,
                user_id=org_id,
                company_id=other.company_id,
                service_id=other_service,
                kind="signal",
                title="t",
                body="b",
                url="/leads",
            )
        )
        session.add(
            OutreachJob(org_id=org_id, company_id=hot.company_id, service_id=service_id, status="succeeded")
        )
        for status, cache_hit in (("ok", False), ("cache_hit", True), ("rate_limited", False)):
            session.add(
                LLMCall(
                    org_id=org_id,
                    purpose="extract",
                    model="m",
                    prompt_version="1",
                    status=status,
                    cache_hit=cache_hit,
                )
            )
        old_call = LLMCall(org_id=org_id, purpose="extract", model="m", prompt_version="1", status="ok")
        old_call.created_at = NOW - timedelta(days=40)
        session.add(old_call)
    h = headers(org_id, "sales")

    with count_queries() as statements:
        res = await client.get("/api/v1/dashboard", params={"period": "week"}, headers=h)
    assert res.status_code == 200, res.text
    assert len(statements) <= 6
    body = res.json()
    assert body["period"] == "week"
    assert datetime.fromisoformat(body["since"]) == period_since("week")
    assert body["companies_total"] == 4 and body["companies_analyzed"] == 1
    assert body["runs"] == {"total": 3, "succeeded": 1, "failed": 1, "running": 1}
    assert body["leads"] == {"hot": 2, "warm": 1, "cold": 0, "disqualified": 0, "new_hot": 2}
    assert body["signals_found"] == 1  # Hot Co's signal detected yesterday; Warm Co's is 20 days old
    assert body["notifications_sent"] == 2 and body["hubspot_pushed"] == 1 and body["outreach_drafts"] == 1
    assert body["llm"] == {"calls": 3, "cache_hits": 1, "rate_limited": 1}
    assert [r["id"] for r in body["recent_runs"]][:2] == [str(running), str(ok)]
    assert len(body["recent_runs"]) == 4 and body["recent_runs"][0]["company_ids"] == [str(hot.company_id)]
    assert len(body["daily"]) == 7
    assert [d["date"] for d in body["daily"]] == [
        (period_since("week") + timedelta(days=i)).date().isoformat() for i in range(7)
    ]
    two_days_ago = next(d for d in body["daily"] if d["date"] == (NOW - timedelta(days=2)).date().isoformat())
    assert two_days_ago["analyzed"] == 2 and two_days_ago["hot"] == 0
    yesterday = next(d for d in body["daily"] if d["date"] == (NOW - timedelta(days=1)).date().isoformat())
    assert yesterday["hot"] == 2 and yesterday["signals"] == 1
    assert sum(d["analyzed"] for d in body["daily"]) == 2

    # a service narrows leads, signals, hot leads, notifications, pushes and drafts
    scoped = (
        await client.get("/api/v1/dashboard", params={"service_id": str(other_service)}, headers=h)
    ).json()
    assert scoped["leads"] == {"hot": 1, "warm": 0, "cold": 0, "disqualified": 0, "new_hot": 1}
    assert scoped["signals_found"] == 0 and scoped["notifications_sent"] == 1
    assert scoped["hubspot_pushed"] == 0 and scoped["outreach_drafts"] == 0
    assert scoped["companies_total"] == 4 and scoped["runs"]["total"] == 3  # org-wide

    month = (await client.get("/api/v1/dashboard", params={"period": "month"}, headers=h)).json()
    assert len(month["daily"]) == 30 and month["companies_analyzed"] == 2 and month["signals_found"] == 2
    today = (await client.get("/api/v1/dashboard", params={"period": "today"}, headers=h)).json()
    assert len(today["daily"]) == 1 and today["runs"]["total"] == 1 and today["companies_analyzed"] == 1
    assert (await client.get("/api/v1/dashboard", params={"period": "year"}, headers=h)).status_code == 422
    assert (await client.get("/api/v1/dashboard")).status_code == 401
