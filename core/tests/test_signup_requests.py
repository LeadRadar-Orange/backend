"""Public company registration request tests (LeadRadar-Orange/backend#17):

- Public endpoint stores a pending registration request with no user, organization, or session cookie.
- Response is identical whether or not the work email already belongs to an existing user.
- Rapid repeated submissions from the same IP are rate limited with 429.
- Tenant RLS sessions cannot read or access core.registration_request.
"""

from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from leadradar_auth import UserAccount, auth_settings
from leadradar_core.db.session import async_session_factory, engine, tenant_session
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.models import Org
from leadradar_core.modules.accounts.orgs import create_organization, create_organization_user
from leadradar_core.modules.signup.models import RegistrationRequest
from leadradar_core.modules.signup.router import reset_signup_rate_limit
from leadradar_core.settings import settings
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    reset_signup_rate_limit()
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    reset_signup_rate_limit()


def _payload(suffix: str, *, work_email: str | None = None, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "company_name": f"Prospect Corp {suffix}",
        "country": "DE",
        "contact_name": "Claire Dupont",
        "work_email": work_email or f"claire-{suffix}@prospect-{suffix}.example",
        "phone": "+49 30 1234567",
        "note": "Interested in signal monitoring for DACH.",
    }
    body.update(overrides)
    return body


async def test_public_registration_request_stores_pending_without_user_org_or_cookie(
    client: httpx.AsyncClient,
) -> None:
    suffix = uuid4().hex[:8]
    raw_email = f"Claire-{suffix}@Prospect-{suffix}.EXAMPLE"
    company_name = f"Prospect Corp {suffix}"

    res = await client.post("/api/v1/signup/requests", json=_payload(suffix, work_email=raw_email))
    assert res.status_code == 201, res.text
    assert res.json() == {
        "status": "pending",
        "message": "Registration request received. Our team will be in touch.",
    }
    assert auth_settings.COOKIE_NAME not in res.cookies
    assert dict(res.cookies) == {}

    normalized_email = raw_email.strip().lower()
    async with async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(RegistrationRequest).where(RegistrationRequest.work_email == normalized_email)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.company_name == company_name
        assert row.country == "DE"
        assert row.contact_name == "Claire Dupont"
        assert row.phone == "+49 30 1234567"
        assert row.note == "Interested in signal monitoring for DACH."
        assert row.status == "pending"
        assert row.approved_org_id is None
        assert row.approved_user_id is None
        assert row.approved_at is None

        user_count = await session.scalar(
            select(func.count()).select_from(UserAccount).where(UserAccount.email == normalized_email)
        )
        assert user_count == 0

        org_count = await session.scalar(
            select(func.count()).select_from(Org).where(Org.name == company_name)
        )
        assert org_count == 0


async def test_registration_response_is_identical_for_existing_and_new_email(
    client: httpx.AsyncClient,
) -> None:
    suffix = uuid4().hex[:8]
    existing_email = f"existing-{suffix}@existing-{suffix}.example"
    new_email = f"brandnew-{suffix}@newco-{suffix}.example"

    async with async_session_factory() as session:
        org = await create_organization(session, f"Existing Org {suffix}")
        await create_organization_user(
            session, org.id, email=existing_email, password="existing-password-123", role="admin"
        )

    new_res = await client.post("/api/v1/signup/requests", json=_payload(suffix, work_email=new_email))
    existing_res = await client.post(
        "/api/v1/signup/requests",
        json=_payload(f"{suffix}2", work_email=existing_email),
    )

    assert new_res.status_code == 201 and existing_res.status_code == 201
    assert new_res.json() == existing_res.json()
    assert auth_settings.COOKIE_NAME not in new_res.cookies
    assert auth_settings.COOKIE_NAME not in existing_res.cookies

    async with async_session_factory() as session:
        existing_user_count = await session.scalar(
            select(func.count()).select_from(UserAccount).where(UserAccount.email == existing_email)
        )
        assert existing_user_count == 1


async def test_registration_validation_and_optional_note(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    assert (
        await client.post("/api/v1/signup/requests", json={"company_name": "Only Name"})
    ).status_code == 422
    assert (
        await client.post("/api/v1/signup/requests", json=_payload(suffix, work_email="not-an-email"))
    ).status_code == 422
    assert (
        await client.post("/api/v1/signup/requests", json={**_payload(suffix), "status": "approved"})
    ).status_code == 422

    without_note = _payload(f"{suffix}n")
    without_note.pop("note")
    res = await client.post("/api/v1/signup/requests", json=without_note)
    assert res.status_code == 201, res.text

    async with async_session_factory() as session:
        row = (
            await session.execute(
                select(RegistrationRequest).where(
                    RegistrationRequest.work_email == str(without_note["work_email"]).lower()
                )
            )
        ).scalar_one()
        assert row.note == ""


async def test_registration_endpoint_is_rate_limited(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "SIGNUP_RATE_LIMIT", 3)
    suffix = uuid4().hex[:8]

    for i in range(3):
        res = await client.post(
            "/api/v1/signup/requests",
            json=_payload(f"{suffix}-{i}"),
        )
        assert res.status_code == 201, res.text

    limited = await client.post("/api/v1/signup/requests", json=_payload(f"{suffix}-over"))
    assert limited.status_code == 429, limited.text
    assert limited.json()["error"]["code"] == "rate_limited"
    assert "retry-after" in limited.headers


async def test_tenant_role_cannot_access_registration_requests() -> None:
    async with tenant_session(uuid4()) as session:
        with pytest.raises(ProgrammingError):
            await session.execute(select(RegistrationRequest))
