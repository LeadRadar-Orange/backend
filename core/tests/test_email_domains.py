"""Organization email-domain allowlist tests (LeadRadar-Orange/backend#16):

- An organization admin replaces its domain list; domains are normalized and compared strictly
  on the lowercased domain after `@` (subdomains do not implicitly match parent domains).
- User creation and verified-email sign-in (Google flow contract) reject addresses outside the list.
- An empty domain list blocks new users and verified-email sign-in, while password login works.
- A domain already claimed by another organization is rejected with 409 Conflict.
"""

from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from leadradar_auth import AuthService, reset_login_rate_limit
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.orgs import create_organization, create_organization_user
from leadradar_core.settings import settings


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


async def _login_headers(client: httpx.AsyncClient, email: str, password: str) -> dict[str, str]:
    client.cookies.clear()
    res = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    token = res.json()["access"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


async def test_org_domains_permissions_matching_and_subdomain_isolation(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    password = "domain-test-password-123"
    orange_domain = f"orange-{suffix}.com"
    mail_subdomain = f"mail.{orange_domain}"

    async with async_session_factory() as session:
        org = await create_organization(session, f"Orange {suffix}")
        await create_organization_user(
            session, org.id, email=f"admin@{orange_domain}", password=password, role="admin"
        )
        await create_organization_user(
            session, org.id, email=f"sales@{orange_domain}", password=password, role="sales"
        )

    admin_headers = await _login_headers(client, f"admin@{orange_domain}", password)
    sales_headers = await _login_headers(client, f"sales@{orange_domain}", password)

    # Access control: anon 401, sales 403, admin 200.
    assert (await client.get("/api/v1/auth/domains")).status_code == 401
    assert (await client.get("/api/v1/auth/domains", headers=sales_headers)).status_code == 403
    assert (
        await client.put("/api/v1/auth/domains", json={"domains": [orange_domain]}, headers=sales_headers)
    ).status_code == 403

    initial = await client.get("/api/v1/auth/domains", headers=admin_headers)
    assert initial.status_code == 200
    assert initial.json() == {"domains": []}

    # Empty list blocks creating any new user, while existing users can still log in by password.
    blocked_empty = await client.post(
        "/api/v1/auth/users",
        json={"email": f"new@{orange_domain}", "password": password, "role": "sales"},
        headers=admin_headers,
    )
    assert blocked_empty.status_code == 422

    # Google / verified-email sign-in also refuses an org with an empty domain list.
    async with async_session_factory() as session:
        assert await AuthService(session).authenticate_verified_email(f"sales@{orange_domain}") is None

    # Save @orange-<suffix>.com (mixed case + leading @ + duplicate).
    saved = await client.put(
        "/api/v1/auth/domains",
        json={"domains": [f"@{orange_domain.upper()}", orange_domain]},
        headers=admin_headers,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"domains": [orange_domain]}

    # Accepts exact domain (case-insensitive) and refuses gmail + unlisted subdomain.
    accepted = await client.post(
        "/api/v1/auth/users",
        json={"email": f"Alice@{orange_domain.upper()}", "password": password, "role": "sales"},
        headers=admin_headers,
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["email"] == f"alice@{orange_domain}"

    gmail_rejected = await client.post(
        "/api/v1/auth/users",
        json={"email": f"alice-{suffix}@gmail.com", "password": password, "role": "sales"},
        headers=admin_headers,
    )
    assert gmail_rejected.status_code == 422

    subdomain_rejected = await client.post(
        "/api/v1/auth/users",
        json={"email": f"a@{mail_subdomain}", "password": password, "role": "sales"},
        headers=admin_headers,
    )
    assert subdomain_rejected.status_code == 422

    # Explicitly listing the subdomain allows it.
    with_subdomain = await client.put(
        "/api/v1/auth/domains",
        json={"domains": [f"@{orange_domain}", mail_subdomain]},
        headers=admin_headers,
    )
    assert with_subdomain.status_code == 200
    assert with_subdomain.json() == {"domains": sorted([orange_domain, mail_subdomain])}

    sub_accepted = await client.post(
        "/api/v1/auth/users",
        json={"email": f"sub@{mail_subdomain}", "password": password, "role": "sales"},
        headers=admin_headers,
    )
    assert sub_accepted.status_code == 201, sub_accepted.text

    # Verified-email login succeeds when domain is listed, then fails once removed, while password login stays allowed.
    async with async_session_factory() as session:
        ok_verified = await AuthService(session).authenticate_verified_email(f"Alice@{orange_domain}")
        assert ok_verified is not None and ok_verified[1].org_id == org.id

    cleared = await client.put("/api/v1/auth/domains", json={"domains": []}, headers=admin_headers)
    assert cleared.status_code == 200 and cleared.json() == {"domains": []}

    async with async_session_factory() as session:
        assert await AuthService(session).authenticate_verified_email(f"alice@{orange_domain}") is None

    still_password_ok = await client.post(
        "/api/v1/auth/login", json={"email": f"alice@{orange_domain}", "password": password}
    )
    assert still_password_ok.status_code == 200


async def test_domain_belongs_to_at_most_one_organization(client: httpx.AsyncClient) -> None:
    suffix = uuid4().hex[:8]
    password = "conflict-test-password-123"
    shared_domain = f"claimed-{suffix}.com"
    second_domain = f"second-{suffix}.com"

    async with async_session_factory() as session:
        org_a = await create_organization(session, f"Org A {suffix}")
        org_b = await create_organization(session, f"Org B {suffix}")
        await create_organization_user(
            session, org_a.id, email=f"admin@{shared_domain}", password=password, role="admin"
        )
        await create_organization_user(
            session, org_b.id, email=f"admin@{second_domain}", password=password, role="admin"
        )

    headers_a = await _login_headers(client, f"admin@{shared_domain}", password)
    headers_b = await _login_headers(client, f"admin@{second_domain}", password)

    claim_a = await client.put(
        "/api/v1/auth/domains", json={"domains": [f"@{shared_domain}"]}, headers=headers_a
    )
    assert claim_a.status_code == 200

    init_b = await client.put("/api/v1/auth/domains", json={"domains": [second_domain]}, headers=headers_b)
    assert init_b.status_code == 200

    # A second organization cannot claim a domain already owned by org_a.
    conflict_b = await client.put(
        "/api/v1/auth/domains",
        json={"domains": [second_domain, f"@{shared_domain}"]},
        headers=headers_b,
    )
    assert conflict_b.status_code == 409, conflict_b.text
    assert (await client.get("/api/v1/auth/domains", headers=headers_b)).json() == {
        "domains": [second_domain]
    }

    # Once org_a drops the domain, org_b can claim it.
    release_a = await client.put("/api/v1/auth/domains", json={"domains": []}, headers=headers_a)
    assert release_a.status_code == 200
    reclaim_b = await client.put(
        "/api/v1/auth/domains",
        json={"domains": [second_domain, shared_domain]},
        headers=headers_b,
    )
    assert reclaim_b.status_code == 200
    assert reclaim_b.json() == {"domains": sorted([shared_domain, second_domain])}
