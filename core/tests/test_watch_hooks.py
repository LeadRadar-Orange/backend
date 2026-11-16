"""Sales-flow backend (spec B1-B5): Watch turns monitoring on, the signal and the tier change inside the
notification, lead hooks, auto-watch on outreach, the news-rule contract and the origin filter.
Real database, fake LLM, no network. Every test uses its own org id (and user ids).
"""

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import leadradar_ai as ai
import pytest
from _lead_fixtures import NOW, headers, seed_lead
from leadradar_ai.testing import FakeLLM
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.integrations import alert_rules
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.intelligence.models import Signal
from leadradar_core.modules.intelligence.service import rescore_company
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.modules.runs.models import AnalysisRun
from leadradar_core.settings import AppSettings, settings
from leadradar_core.worker import scheduled
from leadradar_core.worker.hooks import generate_pending_hooks
from sqlalchemy import delete, select, update
from test_alerts import signal_event, tier_event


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
def user_id() -> UUID:
    return uuid4()


def consumer() -> alert_rules.AlertRulesConsumer:
    return alert_rules.AlertRulesConsumer(AppSettings(_env_file=None, PUBLIC_ORIGIN="https://radar.test"))


async def set_company(company_id: UUID, **values) -> None:
    async with async_session_factory() as session, session.begin():
        await session.execute(update(Company).where(Company.id == company_id).values(**values))


async def company_row(company_id: UUID) -> Company:
    async with async_session_factory() as session:
        return await session.get(Company, company_id)


async def refresh_runs(org_id: UUID) -> list[AnalysisRun]:
    async with async_session_factory() as session:
        stmt = select(AnalysisRun).where(AnalysisRun.org_id == org_id, AnalysisRun.kind == "refresh")
        return list((await session.execute(stmt)).scalars())


async def current_score(company_id: UUID) -> LeadScore:
    async with async_session_factory() as session:
        stmt = select(LeadScore).where(LeadScore.company_id == company_id, LeadScore.is_current.is_(True))
        return (await session.execute(stmt)).scalar_one()


# --- B1: Watch turns monitoring on -------------------------------------------------------------


async def test_watch_makes_the_company_tracked(org_id, user_id, client):
    seeded = await seed_lead(org_id)
    await set_company(seeded.company_id, is_tracked=False, last_analyzed_at=NOW)
    res = await client.post(
        f"/api/v1/companies/{seeded.company_id}/watch", headers=headers(org_id, "sales", user_id)
    )
    assert res.status_code == 200, res.text
    assert (await company_row(seeded.company_id)).is_tracked is True
    assert await refresh_runs(org_id) == []  # fresh data: nothing to refresh


async def test_watch_on_a_company_never_analyzed_queues_one_refresh(org_id, user_id, client):
    seeded = await seed_lead(org_id)  # last_analyzed_at is null
    url = f"/api/v1/companies/{seeded.company_id}/watch"
    assert (await client.post(url, headers=headers(org_id, "sales", user_id))).status_code == 200
    [run] = await refresh_runs(org_id)
    assert (run.status, run.params["company_ids"], run.params["trigger"]) == (
        "queued",
        [str(seeded.company_id)],
        "watch",
    )
    assert run.params["service_ids"] == [str(seeded.service_id)]
    # again, and by another user: the run is still active, no second one
    assert (await client.post(url, headers=headers(org_id, "sales", user_id))).status_code == 200
    assert (await client.post(url, headers=headers(org_id, "sales", uuid4()))).status_code == 200
    assert len(await refresh_runs(org_id)) == 1


async def test_watch_on_stale_data_queues_a_refresh(org_id, user_id, client):
    seeded = await seed_lead(org_id)
    await set_company(
        seeded.company_id, last_analyzed_at=NOW - timedelta(hours=settings.WATCH_STALE_AFTER_H + 1)
    )
    await client.post(
        f"/api/v1/companies/{seeded.company_id}/watch", headers=headers(org_id, "sales", user_id)
    )
    assert len(await refresh_runs(org_id)) == 1


async def test_scheduled_refresh_takes_a_watched_company_the_admin_stopped_tracking(
    org_id, user_id, client, monkeypatch
):
    enqueued = []

    async def fake_enqueue(run_id, company_ids, service_ids):
        enqueued.append((run_id, company_ids, service_ids))

    monkeypatch.setattr(scheduled, "enqueue", fake_enqueue)
    watched, unwatched = await seed_lead(org_id, name="Watched"), await seed_lead(org_id, name="Plain")
    await set_company(watched.company_id, last_analyzed_at=NOW)
    await client.post(
        f"/api/v1/companies/{watched.company_id}/watch", headers=headers(org_id, "sales", user_id)
    )
    for seeded in (watched, unwatched):  # the admin switched monitoring off, the data is due
        await set_company(seeded.company_id, is_tracked=False, last_analyzed_at=NOW - timedelta(days=2))

    [run_id] = await scheduled.refresh_tracked_companies(only_org=org_id)
    assert enqueued == [(run_id, [watched.company_id], [watched.service_id])]


async def test_only_an_admin_changes_is_tracked(org_id, client):
    seeded = await seed_lead(org_id)
    url = f"/api/v1/companies/{seeded.company_id}"
    res = await client.patch(url, json={"is_tracked": False}, headers=headers(org_id, "sales", uuid4()))
    assert res.status_code == 403 and res.json()["error"]["code"] == "forbidden"
    res = await client.patch(url, json={"notes": "call Monday"}, headers=headers(org_id, "sales", uuid4()))
    assert res.status_code == 200 and res.json()["notes"] == "call Monday"
    res = await client.patch(url, json={"is_tracked": False}, headers=headers(org_id, "admin"))
    assert res.status_code == 200 and res.json()["is_tracked"] is False


# --- B2: the signal and the tier change inside the notification -------------------------------


async def test_signal_notification_carries_the_signal_and_its_feedback(org_id, user_id, client):
    seeded = await seed_lead(org_id)
    h = headers(org_id, "sales", user_id)
    await set_company(seeded.company_id, last_analyzed_at=NOW)
    await client.post(f"/api/v1/companies/{seeded.company_id}/watch", headers=h)
    [signal_id] = seeded.signal_ids
    await consumer().handle(
        signal_event(
            org_id,
            seeded.company_id,
            seeded.service_id,
            signal_id=str(signal_id),
            event_date="2026-09-01",
            url="https://news.example.com/a",
            source_name="Reuters",
        )
    )

    [notification] = (await client.get("/api/v1/notifications", headers=h)).json()
    signal = notification["signal"]
    assert signal == {
        "id": str(signal_id),
        "summary": "3 new job postings match 'RPA developer'",
        "quote": "We are hiring RPA developers in Bonn",
        "source_name": "Reuters",
        "source_url": "https://news.example.com/a",
        "event_date": "2026-09-01",
        "polarity": "positive",
        "why_it_matters": signal["why_it_matters"],
        "my_feedback": None,
    }
    assert signal["why_it_matters"] and notification["tier_change"] is None
    assert (
        '"We are hiring RPA developers in Bonn" — Reuters (https://news.example.com/a)'
        in notification["body"]
    )

    res = await client.post(
        f"/api/v1/signals/{signal['id']}/feedback", json={"verdict": "correct"}, headers=h
    )
    assert res.status_code == 201, res.text
    [notification] = (await client.get("/api/v1/notifications", headers=h)).json()
    assert notification["signal"]["my_feedback"] == "correct"

    # a re-analysis removed the signal: the notification shows it as it was, feedback answers 404
    async with async_session_factory() as session, session.begin():
        await session.execute(delete(Signal).where(Signal.id == signal_id))
    [after] = (await client.get("/api/v1/notifications", headers=h)).json()
    assert {k: v for k, v in after["signal"].items() if k != "my_feedback"} == {
        k: v for k, v in signal.items() if k != "my_feedback"
    }
    res = await client.post(f"/api/v1/signals/{signal_id}/feedback", json={"verdict": "incorrect"}, headers=h)
    assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"


async def test_tier_notification_carries_why_now_and_the_hook(org_id, user_id, client):
    seeded = await seed_lead(org_id)
    h = headers(org_id, "sales", user_id)
    res = await client.post(
        "/api/v1/alerts/rules", json={"name": "tiers", "trigger": {"kind": "tier"}}, headers=h
    )
    assert res.status_code == 201, res.text
    score = await current_score(seeded.company_id)
    why_now = [
        {"text": "Runs agentic AI in operations.", "polarity": "positive", "source_name": "gdelt"},
        {"text": "Revenue unknown.", "polarity": "data_gap"},
    ]
    await consumer().handle(
        tier_event(org_id, seeded.company_id, seeded.service_id, why_now=why_now, lead_score_id=str(score.id))
    )
    [notification] = (await client.get("/api/v1/notifications", headers=h)).json()
    change = notification["tier_change"]
    assert (change["tier_before"], change["tier_after"], change["priority"]) == ("warm", "hot", 71.5)
    assert [(r["text"], r["polarity"]) for r in change["why_now"]] == [
        (r["text"], r["polarity"]) for r in why_now
    ]
    assert change["hook"] is None and notification["signal"] is None  # the hook is not generated yet

    async with async_session_factory() as session, session.begin():
        await session.execute(
            update(LeadScore).where(LeadScore.id == score.id).values(hook="Acme runs agentic AI.")
        )
    [notification] = (await client.get("/api/v1/notifications", headers=h)).json()
    assert notification["tier_change"]["hook"] == "Acme runs agentic AI."


# --- B3: lead hooks ----------------------------------------------------------------------------


def hook_llm(text: str | None = None) -> FakeLLM:
    """Answers with `text`, or with a hook built from the input's first signal summary."""

    def answer(request):
        if text is not None:
            return {"hook": text, "signal_ids": []}
        data = json.loads(request.user.split("LEAD (JSON):\n", 1)[1].split("\n\nYour previous", 1)[0])
        first = data["signals"][0]
        return {"hook": f"{data['company']}: {first['summary']}", "signal_ids": [first["id"]]}

    return FakeLLM(answer)


async def test_hook_is_generated_after_the_score_and_reused_while_the_input_is_unchanged(org_id, client):
    seeded = await seed_lead(org_id, name="Acme")
    h = headers(org_id)
    [item] = (
        await client.get("/api/v1/leads", params={"service_id": str(seeded.service_id)}, headers=h)
    ).json()["items"]
    assert item["score"]["hook"] is None and item["score"]["hook_signal_ids"] == []  # the score did not wait

    llm = hook_llm()
    outcomes = await generate_pending_hooks(async_session_factory, llm, limit=1000, only_org=org_id)
    assert outcomes == {"generated": 1}
    [item] = (
        await client.get("/api/v1/leads", params={"service_id": str(seeded.service_id)}, headers=h)
    ).json()["items"]
    assert item["score"]["hook"] == "Acme: Summary: Acme uses agentic AI for RFQs"
    assert item["score"]["hook_signal_ids"] == [str(seeded.signal_ids[0])]
    detail = (
        await client.get(
            f"/api/v1/leads/{seeded.company_id}", params={"service_id": str(seeded.service_id)}, headers=h
        )
    ).json()
    assert detail["score"]["hook"] == item["score"]["hook"]

    # a rescore with nothing changed: a new score row, the same hook, no LLM call
    async with async_session_factory() as session, session.begin():
        await rescore_company(session, org_id, seeded.company_id, seeded.service_id)
    calls = len(llm.calls_for("lead_hook"))
    assert await generate_pending_hooks(async_session_factory, llm, limit=1000, only_org=org_id) == {
        "reused": 1
    }
    assert len(llm.calls_for("lead_hook")) == calls
    assert (await current_score(seeded.company_id)).hook == "Acme: Summary: Acme uses agentic AI for RFQs"


async def test_ungrounded_hooks_are_dropped_on_twenty_leads(org_id):
    service_id = (await seed_lead(org_id, name="Lead 0")).service_id
    companies = [
        (await seed_lead(org_id, name=f"Lead {i}", service_id=service_id)).company_id for i in range(1, 20)
    ]
    answers = iter(range(10_000))

    def answer(request):  # every other answer invents a number
        n = next(answers)
        return {
            "hook": f"Cuts {n + 777_777} jobs." if n % 2 else "Uses agentic AI for RFQs.",
            "signal_ids": [],
        }

    await generate_pending_hooks(async_session_factory, FakeLLM(answer), limit=1000, only_org=org_id)
    async with async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(LeadScore).where(LeadScore.org_id == org_id, LeadScore.is_current.is_(True))
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 20 and all(r.hook_input_hash for r in rows)
    for row in rows:
        assert row.hook in (None, "Uses agentic AI for RFQs.")
        assert "Cuts" not in (row.hook or "")
    assert {r.company_id for r in rows} >= set(companies)


async def test_disqualified_lead_gets_the_rule_template_without_llm(org_id):
    seeded = await seed_lead(org_id)
    async with async_session_factory() as session, session.begin():
        await session.execute(
            update(LeadScore)
            .where(LeadScore.company_id == seeded.company_id, LeadScore.is_current.is_(True))
            .values(
                disqualified=True,
                rule_hits=[
                    {"name": "Existing provider", "kind": "list", "action": "exclude", "cap_value": None}
                ],
            )
        )
    llm = FakeLLM([])
    await generate_pending_hooks(async_session_factory, llm, limit=1000, only_org=org_id)
    assert (await current_score(seeded.company_id)).hook == "Ruled out by your rule “Existing provider”."
    assert llm.calls == []


async def test_quota_leaves_hooks_for_the_next_tick(org_id):
    seeded = await seed_lead(org_id)
    await generate_pending_hooks(
        async_session_factory, FakeLLM([ai.QuotaExhausted("cheap")]), limit=1000, only_org=org_id
    )
    assert (await current_score(seeded.company_id)).hook_input_hash is None


# --- B4: auto-watch ----------------------------------------------------------------------------


async def test_outreach_puts_the_company_under_watch_once(org_id, user_id, client):
    seeded = await seed_lead(org_id)
    await set_company(seeded.company_id, last_analyzed_at=NOW)
    h = headers(org_id, "sales", user_id)
    url = f"/api/v1/leads/{seeded.company_id}/outreach"
    res = await client.post(url, json={}, headers=h)
    assert res.status_code == 202 and res.json()["auto_watched"] is True
    assert (await client.get(f"/api/v1/companies/{seeded.company_id}", headers=h)).json()["watched"] is True
    assert (await client.post(url, json={}, headers=h)).json()["auto_watched"] is False  # already watched

    await client.delete(f"/api/v1/companies/{seeded.company_id}/watch", headers=h)  # Stop watching
    assert (await client.post(url, json={}, headers=h)).json()["auto_watched"] is False
    assert (await client.get(f"/api/v1/companies/{seeded.company_id}", headers=h)).json()["watched"] is False


# --- B5: the news-rule contract and the origin filter -----------------------------------------


async def test_rule_creating_companies_needs_an_icp_filter_and_strength(org_id, user_id, client):
    h = headers(org_id, "sales", user_id)
    loose = {"name": "news", "scope": {"include_new_companies": True}, "trigger": {"kind": "signal"}}
    res = await client.post("/api/v1/alerts/rules", json=loose, headers=h)
    assert res.status_code == 422 and "include_new_companies" in res.text

    weak = {**loose, "scope": {"include_new_companies": True, "countries": ["DE"]}}
    weak["trigger"] = {"kind": "signal", "min_strength": "weak"}
    assert (await client.post("/api/v1/alerts/rules", json=weak, headers=h)).status_code == 422

    narrow = {**weak, "trigger": {"kind": "signal", "min_strength": "moderate"}}
    res = await client.post("/api/v1/alerts/rules", json=narrow, headers=h)
    assert res.status_code == 201, res.text
    created = res.json()
    assert created["scope"]["include_new_companies"] is True and created["email_frequency"] == "daily"

    res = await client.patch(
        f"/api/v1/alerts/rules/{created['id']}", json={"scope": {"include_new_companies": True}}, headers=h
    )
    assert res.status_code == 422

    preview = await client.post("/api/v1/alerts/rules/preview", json=narrow, headers=h)
    assert preview.status_code == 200 and preview.json()["new_companies"] == 0
    plain = {"name": "plain", "trigger": {"kind": "signal"}}
    assert (await client.post("/api/v1/alerts/rules/preview", json=plain, headers=h)).json()[
        "new_companies"
    ] is None


async def test_companies_filter_by_origin(org_id, client):
    news, manual = await seed_lead(org_id, name="From news"), await seed_lead(org_id, name="By hand")
    await set_company(news.company_id, origin="news")
    h = headers(org_id)
    items = (await client.get("/api/v1/companies", params={"origin": "news"}, headers=h)).json()["items"]
    assert [c["id"] for c in items] == [str(news.company_id)]
    both = (await client.get("/api/v1/companies", params={"origin": "news,manual"}, headers=h)).json()[
        "items"
    ]
    assert {c["id"] for c in both} == {str(news.company_id), str(manual.company_id)}
    assert (await client.get("/api/v1/companies", params={"origin": "moon"}, headers=h)).status_code == 422
