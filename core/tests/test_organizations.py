"""Organization account tests (LeadRadar-Orange/backend#12):
- Multiple organizations can coexist cleanly.
- A user belongs to exactly one organization and cannot override org_id at login or via token claims.
- A newly created organization starts empty and copies nothing from other organizations.
- The seeded default organization and its users continue to sign in as before.
"""

from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import leadradar_auth.security as auth_security
import pytest
from _lead_fixtures import create_run, seed_lead
from leadradar_auth import Principal, auth_settings, reset_login_rate_limit
from leadradar_auth.security import decode_access_token
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Company
from leadradar_core.modules.accounts.orgs import (
    create_organization,
    create_organization_user,
    ensure_default_organization,
    get_organization,
    list_organizations,
)
from leadradar_core.modules.config.models import Service
from leadradar_core.modules.leads.models import LeadScore
from leadradar_core.modules.runs.models import AnalysisRun
from leadradar_core.settings import settings
from sqlalchemy import func, select


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    reset_login_rate_limit()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    reset_login_rate_limit()


async def test_two_organizations_can_exist_and_user_belongs_to_one_org() -> None:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        with pytest.raises(ValueError, match="empty"):
            await create_organization(session, "   ")

        org_a = await create_organization(session, f"Acme GmbH {suffix}")
        org_b = await create_organization(session, f"Beta AG {suffix}")

        assert org_a.id != org_b.id
        assert org_a.org_id == org_a.id
        assert org_b.org_id == org_b.id

        fetched_a = await get_organization(session, org_a.id)
        fetched_b = await get_organization(session, org_b.id)
        assert fetched_a is not None and fetched_a.name == f"Acme GmbH {suffix}"
        assert fetched_b is not None and fetched_b.name == f"Beta AG {suffix}"

        listed_ids = {org.id for org in await list_organizations(session)}
        assert {org_a.id, org_b.id} <= listed_ids

        with pytest.raises(ValueError, match="not found"):
            await create_organization_user(
                session,
                uuid4(),
                email=f"missing-{suffix}@example.com",
                password="password-123",
            )

        shared_email = f"alice-{suffix}@acme.example"
        user_a = await create_organization_user(
            session,
            org_a.id,
            email=shared_email,
            password="password-123",
            role="admin",
            full_name="Alice A",
        )
        user_b = await create_organization_user(
            session,
            org_b.id,
            email=f"bob-{suffix}@beta.example",
            password="password-123",
            role="sales",
            full_name="Bob B",
        )
        assert user_a.org_id == org_a.id
        assert user_b.org_id == org_b.id

        # One email cannot belong to a second organization.
        with pytest.raises(ValueError, match="already exists"):
            await create_organization_user(
                session,
                org_b.id,
                email=shared_email,
                password="password-456",
            )


async def test_client_cannot_choose_another_org_at_login_or_via_token_claim(
    client: httpx.AsyncClient,
) -> None:
    suffix = uuid4().hex[:8]
    domain_a = f"acme-{suffix}.example"
    email = f"admin-{suffix}@{domain_a}"
    password = "strong-password-123"

    async with async_session_factory() as session:
        org_a = await create_organization(session, f"Org A {suffix}")
        org_b = await create_organization(session, f"Org B {suffix}")
        user = await create_organization_user(
            session,
            org_a.id,
            email=email,
            password=password,
            role="admin",
            full_name="Admin A",
        )

    login_res = await client.post(
        f"/api/v1/auth/login?org_id={org_b.id}",
        json={
            "email": email,
            "password": password,
            "org_id": str(org_b.id),
            "org": str(org_b.id),
        },
        headers={"X-Org-Id": str(org_b.id)},
    )
    assert login_res.status_code == 200, login_res.text
    login_data = login_res.json()
    assert login_data["user"]["org_id"] == str(org_a.id)
    assert decode_access_token(login_data["access"])["org"] == str(org_a.id)

    cookie_token = login_res.cookies.get(auth_settings.COOKIE_NAME)
    assert cookie_token is not None
    assert decode_access_token(cookie_token)["org"] == str(org_a.id)

    me_res = await client.get("/api/v1/auth/me")
    assert me_res.status_code == 200, me_res.text
    assert me_res.json()["org_id"] == str(org_a.id)
    client.cookies.clear()

    token_res = await client.post(
        "/api/v1/auth/token",
        data={"username": email, "password": password, "org_id": str(org_b.id)},
    )
    assert token_res.status_code == 200, token_res.text
    assert decode_access_token(token_res.json()["access_token"])["org"] == str(org_a.id)

    # Allow org_a's domain, then verify admin user creation ignores request org_id and binds to principal.org_id.
    domains_res = await client.put(
        "/api/v1/auth/domains",
        json={"domains": [domain_a]},
        headers={"Authorization": f"Bearer {login_data['access']}"},
    )
    assert domains_res.status_code == 200, domains_res.text

    created_res = await client.post(
        "/api/v1/auth/users",
        json={
            "email": f"member-{suffix}@{domain_a}",
            "password": password,
            "role": "sales",
            "org_id": str(org_b.id),
        },
        headers={"Authorization": f"Bearer {login_data['access']}"},
    )
    assert created_res.status_code == 201, created_res.text
    assert created_res.json()["org_id"] == str(org_a.id)

    # A forged org claim on a valid signature is overridden from auth.user_account.
    tampered_token = auth_security.create_access_token_without_user(
        Principal(user_id=user.id, org_id=org_b.id, email=email, role="admin")
    )
    tampered_headers = {"Authorization": f"Bearer {tampered_token}"}
    me_tampered = await client.get("/api/v1/auth/me", headers=tampered_headers)
    assert me_tampered.status_code == 200
    assert me_tampered.json()["org_id"] == str(org_a.id)

    refreshed = await client.post("/api/v1/auth/refresh", headers=tampered_headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["user"]["org_id"] == str(org_a.id)
    assert decode_access_token(refreshed.json()["access"])["org"] == str(org_a.id)


async def test_new_organization_starts_empty_and_copies_nothing(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        org_a = await create_organization(session, f"Source Org {suffix}")
        org_b = await create_organization(session, f"Empty Org {suffix}")
        await create_organization_user(
            session,
            org_b.id,
            email=f"founder-{suffix}@empty.example",
            password="empty-org-password-123",
            role="admin",
        )

    await seed_lead(org_a.id, name=f"Seeded Co {suffix}")
    await create_run(org_a.id)

    async with async_session_factory() as session:
        for model in (Service, Company, AnalysisRun, LeadScore):
            count = (
                await session.execute(select(func.count()).select_from(model).where(model.org_id == org_b.id))
            ).scalar_one()
            assert count == 0

    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": f"founder-{suffix}@empty.example", "password": "empty-org-password-123"},
    )
    assert login_res.status_code == 200, login_res.text
    auth_headers = {"Authorization": f"Bearer {login_res.json()['access']}"}
    client.cookies.clear()

    services_res = await client.get("/api/v1/services", headers=auth_headers)
    assert services_res.status_code == 200
    assert services_res.json() == []

    companies_res = await client.get("/api/v1/companies", headers=auth_headers)
    assert companies_res.status_code == 200
    assert companies_res.json()["items"] == []

    runs_res = await client.get("/api/v1/runs", headers=auth_headers)
    assert runs_res.status_code == 200
    assert runs_res.json() == []

    leads_res = await client.get("/api/v1/leads", headers=auth_headers)
    assert leads_res.status_code == 200
    assert leads_res.json()["items"] == []

    domains_res = await client.get("/api/v1/auth/domains", headers=auth_headers)
    assert domains_res.status_code == 200
    assert domains_res.json() == {"domains": []}


async def test_seeded_organization_and_its_users_still_sign_in(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    email = f"seeded-{suffix}@leadradar.ai"
    password = "seeded-user-password-123"

    async with async_session_factory() as session:
        default_org, created = await ensure_default_organization(session)
        assert default_org.id == settings.DEFAULT_ORG_ID
        assert created is False  # migration already seeded the default organization
        await create_organization_user(
            session,
            default_org.id,
            email=email,
            password=password,
            role="sales",
            full_name="Seeded Sales",
        )

    login_res = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login_res.status_code == 200, login_res.text
    data = login_res.json()
    assert data["user"]["org_id"] == str(settings.DEFAULT_ORG_ID)
    assert decode_access_token(data["access"])["org"] == str(settings.DEFAULT_ORG_ID)
    assert auth_settings.COOKIE_NAME in login_res.cookies

    me_res = await client.get("/api/v1/auth/me")
    assert me_res.status_code == 200, me_res.text
    assert me_res.json()["org_id"] == str(settings.DEFAULT_ORG_ID)
