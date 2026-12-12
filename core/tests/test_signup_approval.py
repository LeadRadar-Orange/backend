"""Signup approval tests (LeadRadar-Orange/backend#18):

- Approving a pending registration request creates an empty organization, its first admin
  user, and a domain allowlist containing only the contact's email domain.
- Approving the same request a second time fails and leaves a single organization and admin.
- Domain conflicts or existing emails roll back atomically without partial state.
- Approval works via CLI (`lr approve-signup`) with no customer/admin HTTP route.
"""

from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from _lead_fixtures import seed_lead
from fastapi.testclient import TestClient
from leadradar_auth import DomainConflictError, OrgEmailDomain, UserAccount, reset_login_rate_limit
from leadradar_core.cli import app as cli_app
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Org
from leadradar_core.modules.accounts.orgs import create_organization, create_organization_user
from leadradar_core.modules.signup.models import RegistrationRequest
from leadradar_core.modules.signup.router import reset_signup_rate_limit
from leadradar_core.modules.signup.service import approve_registration_request
from leadradar_core.settings import settings
from sqlalchemy import func, select
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    reset_signup_rate_limit()
    reset_login_rate_limit()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    reset_signup_rate_limit()
    reset_login_rate_limit()


async def _submit_request(
    client: httpx.AsyncClient, suffix: str, *, email: str, company_name: str
) -> RegistrationRequest:
    res = await client.post(
        "/api/v1/signup/requests",
        json={
            "company_name": company_name,
            "country": "FR",
            "contact_name": f"Contact {suffix}",
            "work_email": email,
            "phone": "+33 1 23 45 67 89",
            "note": "Ready to onboard",
        },
    )
    assert res.status_code == 201, res.text
    async with async_session_factory() as session:
        return (
            await session.execute(
                select(RegistrationRequest)
                .where(RegistrationRequest.work_email == email.strip().lower())
                .order_by(RegistrationRequest.created_at.desc())
                .limit(1)
            )
        ).scalar_one()


async def test_approve_signup_creates_isolated_org_admin_and_domain_list(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    domain = f"approved-{suffix}.com"
    work_email = f"Founder-{suffix}@{domain}"
    company_name = f"Approved Co {suffix}"
    password = "approved-admin-password-123"

    # Seed another org with a company & lead to confirm the new admin sees none of its data.
    async with async_session_factory() as session:
        other_org = await create_organization(session, f"Other Org {suffix}")
    seeded_other = await seed_lead(other_org.id, name=f"Secret Other Co {suffix}")

    req = await _submit_request(client, suffix, email=work_email, company_name=company_name)

    async with async_session_factory() as session:
        result = await approve_registration_request(session, req.id, password)

    assert result.request.status == "approved"
    assert result.request.approved_org_id == result.org.id
    assert result.request.approved_user_id == result.user.id
    assert result.request.approved_at is not None
    assert result.domains == [domain]

    # Contact signs in with the supplied password and has admin access to the empty org only.
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": work_email.lower(), "password": password},
    )
    assert login_res.status_code == 200, login_res.text
    login_data = login_res.json()
    assert login_data["user"]["role"] == "admin"
    assert login_data["user"]["org_id"] == str(result.org.id)
    auth_headers = {"Authorization": f"Bearer {login_data['access']}"}
    client.cookies.clear()

    domains_res = await client.get("/api/v1/auth/domains", headers=auth_headers)
    assert domains_res.status_code == 200
    assert domains_res.json() == {"domains": [domain]}

    assert (await client.get("/api/v1/companies", headers=auth_headers)).json()["items"] == []
    assert (await client.get("/api/v1/services", headers=auth_headers)).json() == []
    assert (await client.get("/api/v1/leads", headers=auth_headers)).json()["items"] == []
    assert (await client.get("/api/v1/runs", headers=auth_headers)).json() == []
    assert (
        await client.get(f"/api/v1/companies/{seeded_other.company_id}", headers=auth_headers)
    ).status_code == 404


async def test_second_approval_fails_and_leaves_one_organization(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    domain = f"once-{suffix}.com"
    email = f"owner-{suffix}@{domain}"
    company_name = f"Once Org {suffix}"
    password = "once-admin-password-123"

    req = await _submit_request(client, suffix, email=email, company_name=company_name)

    async with async_session_factory() as session:
        await approve_registration_request(session, req.id, password)

    async with async_session_factory() as session:
        with pytest.raises(ValueError, match="already approved"):
            await approve_registration_request(session, req.id, password)

    async with async_session_factory() as session:
        org_count = await session.scalar(
            select(func.count()).select_from(Org).where(Org.name == company_name)
        )
        user_count = await session.scalar(
            select(func.count()).select_from(UserAccount).where(UserAccount.email == email)
        )
        assert org_count == 1
        assert user_count == 1


async def test_approval_rolls_back_atomically_on_domain_conflict_or_existing_user(
    client: httpx.AsyncClient,
) -> None:
    suffix = uuid4().hex[:8]

    # Case A: domain already owned by another organization -> DomainConflictError, no partial org created.
    conflict_domain = f"claimed-{suffix}.com"
    async with async_session_factory() as session:
        owner_org = await create_organization(session, f"Domain Owner {suffix}")
        owner_org_id = owner_org.id
        from leadradar_auth import AuthService

        await AuthService(session).replace_domains(owner_org_id, [conflict_domain])

    conflict_company = f"Conflict Co {suffix}"
    req_conflict = await _submit_request(
        client, suffix, email=f"new-{suffix}@{conflict_domain}", company_name=conflict_company
    )

    async with async_session_factory() as session:
        with pytest.raises(DomainConflictError):
            await approve_registration_request(session, req_conflict.id, "pass-12345")

    async with async_session_factory() as session:
        refreshed = await session.get(RegistrationRequest, req_conflict.id)
        assert refreshed is not None and refreshed.status == "pending" and refreshed.approved_org_id is None
        assert (
            await session.scalar(select(func.count()).select_from(Org).where(Org.name == conflict_company))
            == 0
        )

    # Case B: email already belongs to another user (even if domain is unclaimed) -> rolls back org + domain.
    taken_domain = f"taken-{suffix}.com"
    taken_email = f"taken-{suffix}@{taken_domain}"
    async with async_session_factory() as session:
        existing_org = await create_organization(session, f"Existing User Org {suffix}")
        await create_organization_user(
            session, existing_org.id, email=taken_email, password="existing-password-123", role="sales"
        )

    taken_company = f"Taken Co {suffix}"
    req_taken = await _submit_request(client, f"{suffix}b", email=taken_email, company_name=taken_company)

    async with async_session_factory() as session:
        with pytest.raises(ValueError, match="already exists"):
            await approve_registration_request(session, req_taken.id, "pass-12345")

    async with async_session_factory() as session:
        refreshed = await session.get(RegistrationRequest, req_taken.id)
        assert refreshed is not None and refreshed.status == "pending" and refreshed.approved_org_id is None
        assert (
            await session.scalar(select(func.count()).select_from(Org).where(Org.name == taken_company)) == 0
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(OrgEmailDomain).where(OrgEmailDomain.domain == taken_domain)
            )
            == 0
        )


def test_cli_approve_signup_command_and_no_http_route() -> None:
    settings.ENV = "test"
    reset_signup_rate_limit()
    reset_login_rate_limit()

    suffix = uuid4().hex[:8]
    domain = f"cli-{suffix}.com"
    email = f"cli-admin-{suffix}@{domain}"
    company_name = f"CLI Org {suffix}"
    password = "cli-secret-password-987"

    with TestClient(create_app()) as tc:
        created = tc.post(
            "/api/v1/signup/requests",
            json={
                "company_name": company_name,
                "country": "AT",
                "contact_name": "CLI Contact",
                "work_email": email,
                "phone": "+43 1 5550100",
                "note": "",
            },
        )
        assert created.status_code == 201, created.text
        assert tc.get("/api/v1/signup/requests").status_code == 405
        assert tc.post(f"/api/v1/signup/requests/{uuid4()}/approve").status_code == 404

    import asyncio

    async def _get_req_id() -> str:
        try:
            async with async_session_factory() as session:
                row = (
                    await session.execute(
                        select(RegistrationRequest).where(RegistrationRequest.work_email == email)
                    )
                ).scalar_one()
                return str(row.id)
        finally:
            await engine.dispose()

    req_id = asyncio.run(_get_req_id())

    runner = CliRunner()
    res1 = runner.invoke(cli_app, ["approve-signup", req_id, "--password", password])
    assert res1.exit_code == 0, res1.output
    assert password not in res1.output
    assert email in res1.output

    # Second CLI invocation on the same request must fail cleanly.
    res2 = runner.invoke(cli_app, ["approve-signup", req_id, "--password", password])
    assert res2.exit_code == 1

    with TestClient(create_app()) as tc:
        login = tc.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert login.status_code == 200, login.text
        token = login.json()["access"]
        domains = tc.get("/api/v1/auth/domains", headers={"Authorization": f"Bearer {token}"})
        assert domains.status_code == 200
        assert domains.json() == {"domains": [domain]}
