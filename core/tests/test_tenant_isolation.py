"""Multi-tenant isolation tests (LeadRadar-Orange/backend#13):

Two real organizations sign in via /api/v1/auth/login. Every read and write
against another organization's companies, documents, signals, scores, services,
questions, ICP, revisions, rules, scoring profiles, runs, alerts, outreach,
integrations, or users must stay isolated and return 404 (or 422 on body
reference checks where the existing contract requires 422).
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
from _lead_fixtures import create_run, question, seed_lead
from leadradar_auth import reset_login_rate_limit
from leadradar_auth.models import UserAccount
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.accounts.orgs import create_organization, create_organization_user
from leadradar_core.modules.alerts import router as alerts_router
from leadradar_core.modules.config import router as config_router
from leadradar_core.modules.config import suggest_router
from leadradar_core.modules.config.models import (
    DisqualificationRule,
    ICPProfile,
    ScoringProfile,
    Service,
    SignalQuestion,
)
from leadradar_core.modules.feedback.models import Feedback
from leadradar_core.modules.outreach import service as outreach_service
from leadradar_core.modules.runs import service as runs_service
from leadradar_core.modules.runs.models import AnalysisRun
from leadradar_core.settings import settings
from sqlalchemy import func, select


@dataclass
class TenantContext:
    org_id: UUID
    user_id: UUID
    headers: dict[str, str]
    service_id: UUID
    company_id: UUID
    document_id: UUID
    signal_id: UUID
    question_id: UUID
    run_id: UUID


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    reset_login_rate_limit()
    app = create_app()
    app.dependency_overrides[suggest_router.get_assist_llm] = lambda: object()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
    reset_login_rate_limit()


@pytest.fixture
def fake_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_expand(_question_id: UUID) -> bool:
        return False

    async def noop_enqueue(*_args, **_kwargs) -> int:
        return 0

    async def noop_outreach(_job_id: UUID) -> bool:
        return False

    async def noop_watch(*_args, **_kwargs) -> bool:
        return False

    monkeypatch.setattr(config_router, "enqueue_expand", noop_expand)
    monkeypatch.setattr(runs_service, "enqueue_analysis", noop_enqueue)
    monkeypatch.setattr(outreach_service, "enqueue_outreach", noop_outreach)
    monkeypatch.setattr(alerts_router, "start_watch_refresh", noop_watch)


async def _login_headers(client: httpx.AsyncClient, email: str, password: str) -> dict[str, str]:
    client.cookies.clear()
    res = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    token = res.json()["access"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


async def _setup_tenants(client: httpx.AsyncClient) -> tuple[TenantContext, TenantContext]:
    suffix = uuid4().hex[:8]
    password = "tenant-isolation-pass-123"
    email_a = f"admin-a-{suffix}@org-a.example"
    email_b = f"admin-b-{suffix}@org-b.example"

    async with async_session_factory() as session:
        org_a = await create_organization(session, f"Org A {suffix}")
        org_b = await create_organization(session, f"Org B {suffix}")
        user_a = await create_organization_user(
            session, org_a.id, email=email_a, password=password, role="admin", full_name="Admin A"
        )
        user_b = await create_organization_user(
            session, org_b.id, email=email_b, password=password, role="admin", full_name="Admin B"
        )

    headers_a = await _login_headers(client, email_a, password)
    headers_b = await _login_headers(client, email_b, password)

    seeded_a = await seed_lead(org_a.id, name=f"Alpha Logistics {suffix}")
    seeded_b = await seed_lead(org_b.id, name=f"Beta Manufacturing {suffix}")
    q_a = await question(seeded_a.service_id, "ia_ai_projects")
    q_b = await question(seeded_b.service_id, "ia_ai_projects")
    run_a = await create_run(org_a.id)
    run_b = await create_run(org_b.id)

    ctx_a = TenantContext(
        org_id=org_a.id,
        user_id=user_a.id,
        headers=headers_a,
        service_id=seeded_a.service_id,
        company_id=seeded_a.company_id,
        document_id=seeded_a.document_id,
        signal_id=seeded_a.signal_ids[0],
        question_id=q_a.id,
        run_id=run_a,
    )
    ctx_b = TenantContext(
        org_id=org_b.id,
        user_id=user_b.id,
        headers=headers_b,
        service_id=seeded_b.service_id,
        company_id=seeded_b.company_id,
        document_id=seeded_b.document_id,
        signal_id=seeded_b.signal_ids[0],
        question_id=q_b.id,
        run_id=run_b,
    )
    return ctx_a, ctx_b


async def test_companies_documents_and_users_are_isolated_by_org(
    client: httpx.AsyncClient, fake_workers: None
) -> None:
    ctx_a, ctx_b = await _setup_tenants(client)

    # Reads: Org A lists only Org A's company and users.
    companies_res = await client.get("/api/v1/companies", headers=ctx_a.headers)
    assert companies_res.status_code == 200, companies_res.text
    company_ids = {item["id"] for item in companies_res.json()["items"]}
    assert str(ctx_a.company_id) in company_ids
    assert str(ctx_b.company_id) not in company_ids

    assert (
        await client.get(f"/api/v1/companies/{ctx_b.company_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/companies/{ctx_b.company_id}/documents", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/companies/{ctx_a.company_id}/documents", headers=ctx_a.headers)
    ).status_code == 200

    # Writes on foreign company return 404 and leave Org B's row intact.
    assert (
        await client.patch(
            f"/api/v1/companies/{ctx_b.company_id}",
            headers=ctx_a.headers,
            json={"name": "Hijacked Company"},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/companies/{ctx_b.company_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.post(f"/api/v1/companies/{ctx_b.company_id}/watch", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/companies/{ctx_b.company_id}/watch", headers=ctx_a.headers)
    ).status_code == 404

    # Users: Org A lists only Org A users; PATCH on Org B user returns 404 and mutates nothing.
    users_res = await client.get("/api/v1/auth/users", headers=ctx_a.headers)
    assert users_res.status_code == 200, users_res.text
    listed_user_ids = {u["id"] for u in users_res.json()}
    assert str(ctx_a.user_id) in listed_user_ids
    assert str(ctx_b.user_id) not in listed_user_ids

    assert (
        await client.patch(
            f"/api/v1/auth/users/{ctx_b.user_id}",
            headers=ctx_a.headers,
            json={"role": "sales", "is_active": False},
        )
    ).status_code == 404

    async with async_session_factory() as session:
        company_b = await session.get(Company, ctx_b.company_id)
        user_b = await session.get(UserAccount, ctx_b.user_id)
        assert company_b is not None and not company_b.name.startswith("Hijacked")
        assert user_b is not None and user_b.role == "admin" and user_b.is_active is True


async def test_services_questions_icp_rules_revisions_and_scoring_profiles_are_isolated(
    client: httpx.AsyncClient, fake_workers: None
) -> None:
    ctx_a, ctx_b = await _setup_tenants(client)

    # Seed Org B config revisions, rule, ICP, and updated scoring profile as Org B.
    patch_q_b = await client.patch(
        f"/api/v1/questions/{ctx_b.question_id}", headers=ctx_b.headers, json={"weight": "medium"}
    )
    assert patch_q_b.status_code == 200, patch_q_b.text

    put_icp_b = await client.put(
        f"/api/v1/services/{ctx_b.service_id}/icp",
        headers=ctx_b.headers,
        json={"countries": ["DE"], "employees_min": 50},
    )
    assert put_icp_b.status_code == 200, put_icp_b.text

    rule_res_b = await client.post(
        f"/api/v1/services/{ctx_b.service_id}/rules",
        headers=ctx_b.headers,
        json={
            "name": "tiny-company",
            "kind": "firmographic",
            "condition": {"field": "employees", "op": "lt", "value": 10},
            "action": "flag",
        },
    )
    assert rule_res_b.status_code == 201, rule_res_b.text
    rule_b_id = rule_res_b.json()["id"]

    profile_res_b = await client.put(
        f"/api/v1/services/{ctx_b.service_id}/scoring-profile",
        headers=ctx_b.headers,
        json={"params": {}},
    )
    assert profile_res_b.status_code == 200, profile_res_b.text
    profile_b_ver = profile_res_b.json()["version"]

    hist_b = await client.get(f"/api/v1/services/{ctx_b.service_id}/history", headers=ctx_b.headers)
    assert hist_b.status_code == 200, hist_b.text
    rev_b_id = hist_b.json()[0]["id"]

    # Reads: Org A sees only Org A services and gets 404 on every Org B config read.
    services_res = await client.get("/api/v1/services", headers=ctx_a.headers)
    assert services_res.status_code == 200, services_res.text
    service_ids = {s["id"] for s in services_res.json()}
    assert str(ctx_a.service_id) in service_ids
    assert str(ctx_b.service_id) not in service_ids

    for path in (
        f"/api/v1/services/{ctx_b.service_id}",
        f"/api/v1/services/{ctx_b.service_id}/questions",
        f"/api/v1/services/{ctx_b.service_id}/icp",
        f"/api/v1/services/{ctx_b.service_id}/history",
        f"/api/v1/services/{ctx_b.service_id}/rules",
        f"/api/v1/services/{ctx_b.service_id}/scoring-profile",
    ):
        assert (await client.get(path, headers=ctx_a.headers)).status_code == 404, path

    # Writes & previews on Org B config resources return 404 and mutate nothing.
    assert (
        await client.patch(
            f"/api/v1/services/{ctx_b.service_id}", headers=ctx_a.headers, json={"name": "Hijacked"}
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/services/{ctx_b.service_id}/questions",
            headers=ctx_a.headers,
            json={"key": "cross_org_q", "text": "Cross-org?"},
        )
    ).status_code == 404
    assert (
        await client.post(f"/api/v1/services/{ctx_b.service_id}/questions/suggest", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/v1/questions/{ctx_b.question_id}", headers=ctx_a.headers, json={"weight": "low"}
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/questions/{ctx_b.question_id}/preview", headers=ctx_a.headers, json={"weight": "low"}
        )
    ).status_code == 404
    assert (
        await client.post(f"/api/v1/questions/{ctx_b.question_id}/expand", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/questions/{ctx_b.question_id}", headers=ctx_a.headers)
    ).status_code == 404

    assert (
        await client.put(
            f"/api/v1/services/{ctx_b.service_id}/icp",
            headers=ctx_a.headers,
            json={"countries": ["US"]},
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/services/{ctx_b.service_id}/icp/preview",
            headers=ctx_a.headers,
            json={"countries": ["US"]},
        )
    ).status_code == 404
    assert (
        await client.post(f"/api/v1/revisions/{rev_b_id}/revert", headers=ctx_a.headers)
    ).status_code == 404

    assert (
        await client.post(
            f"/api/v1/services/{ctx_b.service_id}/rules",
            headers=ctx_a.headers,
            json={
                "name": "hijack-rule",
                "kind": "firmographic",
                "condition": {"field": "employees", "op": "lt", "value": 5},
                "action": "flag",
            },
        )
    ).status_code == 404
    assert (
        await client.patch(f"/api/v1/rules/{rule_b_id}", headers=ctx_a.headers, json={"name": "hijacked"})
    ).status_code == 404
    assert (await client.delete(f"/api/v1/rules/{rule_b_id}", headers=ctx_a.headers)).status_code == 404
    assert (
        await client.put(
            f"/api/v1/services/{ctx_b.service_id}/scoring-profile",
            headers=ctx_a.headers,
            json={"params": {}},
        )
    ).status_code == 404

    async with async_session_factory() as session:
        service_b = await session.get(Service, ctx_b.service_id)
        q_b = await session.get(SignalQuestion, ctx_b.question_id)
        icp_b = (
            await session.execute(select(ICPProfile).where(ICPProfile.service_id == ctx_b.service_id))
        ).scalar_one()
        rule_b = await session.get(DisqualificationRule, UUID(rule_b_id))
        current_prof = (
            await session.execute(
                select(ScoringProfile).where(
                    ScoringProfile.service_id == ctx_b.service_id, ScoringProfile.is_current.is_(True)
                )
            )
        ).scalar_one()

        assert service_b is not None and service_b.name != "Hijacked"
        assert q_b is not None and q_b.weight == "medium" and q_b.is_active is True
        assert icp_b.countries == ["DE"]
        assert rule_b is not None and rule_b.name == "tiny-company"
        assert current_prof.version == profile_b_ver


async def test_leads_signals_scores_dashboard_feedback_outreach_and_hubspot_are_isolated(
    client: httpx.AsyncClient, fake_workers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx_a, ctx_b = await _setup_tenants(client)
    monkeypatch.setattr(settings, "FEATURE_OUTREACH", True)
    monkeypatch.setattr(settings, "FEATURE_HUBSPOT", True)
    monkeypatch.setattr(settings, "HUBSPOT_PRIVATE_APP_TOKEN", "test-hubspot-token")

    # Org B creates a valid outreach job so its UUID exists in DB.
    outreach_b = await client.post(
        f"/api/v1/leads/{ctx_b.company_id}/outreach",
        headers=ctx_b.headers,
        json={"service_id": str(ctx_b.service_id)},
    )
    assert outreach_b.status_code == 202, outreach_b.text
    job_b_id = outreach_b.json()["id"]

    # Leads & dashboard reads: Org A sees only Org A rows and gets 404 for foreign company/service/run.
    leads_res = await client.get("/api/v1/leads", headers=ctx_a.headers)
    assert leads_res.status_code == 200, leads_res.text
    lead_company_ids = {item["company"]["id"] for item in leads_res.json()["items"]}
    assert str(ctx_a.company_id) in lead_company_ids
    assert str(ctx_b.company_id) not in lead_company_ids

    assert (
        await client.get(f"/api/v1/leads?run_ids={ctx_b.run_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/leads?service_id={ctx_b.service_id}", headers=ctx_a.headers)
    ).status_code == 404
    summary_a = await client.get("/api/v1/leads/summary", headers=ctx_a.headers)
    assert summary_a.status_code == 200, summary_a.text
    assert summary_a.json()["total"] == 1
    summary_foreign = await client.get(
        f"/api/v1/leads/summary?service_id={ctx_b.service_id}", headers=ctx_a.headers
    )
    assert summary_foreign.status_code == 200, summary_foreign.text
    assert summary_foreign.json()["total"] == 0
    assert summary_foreign.json()["new_signals_7d"] == 0
    assert summary_foreign.json()["trends_top"] == []
    assert (
        await client.get(f"/api/v1/leads/export.csv?service_id={ctx_b.service_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/dashboard?service_id={ctx_b.service_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (await client.get(f"/api/v1/leads/{ctx_b.company_id}", headers=ctx_a.headers)).status_code == 404
    assert (
        await client.get(
            f"/api/v1/leads/{ctx_a.company_id}?service_id={ctx_b.service_id}", headers=ctx_a.headers
        )
    ).status_code == 404

    dash_a = await client.get("/api/v1/dashboard", headers=ctx_a.headers)
    assert dash_a.status_code == 200, dash_a.text
    assert dash_a.json()["companies_total"] == 1
    assert dash_a.json()["runs"]["total"] == 1

    # Signal & lead feedback writes against Org B return 404 and create no Feedback row.
    assert (
        await client.post(
            f"/api/v1/signals/{ctx_b.signal_id}/feedback",
            headers=ctx_a.headers,
            json={"verdict": "correct"},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/signals/{ctx_b.signal_id}/feedback", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/leads/{ctx_b.company_id}/feedback",
            headers=ctx_a.headers,
            json={"verdict": "good_fit", "service_id": str(ctx_b.service_id)},
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/leads/{ctx_a.company_id}/feedback",
            headers=ctx_a.headers,
            json={"verdict": "good_fit", "service_id": str(ctx_b.service_id)},
        )
    ).status_code == 404

    # Outreach & HubSpot push reject foreign company/service/job with 404.
    assert (
        await client.post(f"/api/v1/leads/{ctx_b.company_id}/outreach", headers=ctx_a.headers, json={})
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/leads/{ctx_a.company_id}/outreach",
            headers=ctx_a.headers,
            json={"service_id": str(ctx_b.service_id)},
        )
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/leads/{ctx_b.company_id}/outreach/{job_b_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/leads/{ctx_a.company_id}/outreach/{job_b_id}", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.post(f"/api/v1/leads/{ctx_b.company_id}/push/hubspot", headers=ctx_a.headers)
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/leads/{ctx_a.company_id}/push/hubspot",
            headers=ctx_a.headers,
            json={"service_id": str(ctx_b.service_id)},
        )
    ).status_code == 404

    async with async_session_factory() as session:
        fb_count = await session.scalar(
            select(func.count())
            .select_from(Feedback)
            .where(Feedback.org_id.in_((ctx_a.org_id, ctx_b.org_id)))
        )
        assert fb_count == 0


async def test_runs_and_events_are_isolated_by_org(client: httpx.AsyncClient, fake_workers: None) -> None:
    ctx_a, ctx_b = await _setup_tenants(client)

    # Reads: GET /runs returns only Org A runs; foreign run detail and SSE return 404.
    runs_res = await client.get("/api/v1/runs", headers=ctx_a.headers)
    assert runs_res.status_code == 200, runs_res.text
    run_ids = {r["id"] for r in runs_res.json()}
    assert str(ctx_a.run_id) in run_ids
    assert str(ctx_b.run_id) not in run_ids

    for method, path in (
        ("GET", f"/api/v1/runs/{ctx_b.run_id}"),
        ("POST", f"/api/v1/runs/{ctx_b.run_id}/cancel"),
        ("POST", f"/api/v1/runs/{ctx_b.run_id}/retry-failed"),
        ("GET", f"/api/v1/runs/{ctx_b.run_id}/events"),
        ("POST", f"/api/v1/runs/{ctx_b.run_id}/events"),
    ):
        res = await client.request(method, path, headers=ctx_a.headers)
        assert res.status_code == 404, f"{method} {path} -> {res.status_code} {res.text}"

    # Write: POST /runs rejects foreign company_ids and foreign service_ids (422 per runs contract)
    # without creating any new run in the database.
    bad_company_run = await client.post(
        "/api/v1/runs", headers=ctx_a.headers, json={"company_ids": [str(ctx_b.company_id)]}
    )
    assert bad_company_run.status_code == 422
    bad_service_run = await client.post(
        "/api/v1/runs",
        headers=ctx_a.headers,
        json={"company_ids": [str(ctx_a.company_id)], "service_ids": [str(ctx_b.service_id)]},
    )
    assert bad_service_run.status_code == 422

    async with async_session_factory() as session:
        total_runs = await session.scalar(
            select(func.count())
            .select_from(AnalysisRun)
            .where(AnalysisRun.org_id.in_((ctx_a.org_id, ctx_b.org_id)))
        )
        assert total_runs == 2
