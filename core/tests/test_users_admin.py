from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from leadradar_auth.schemas import Principal
from leadradar_auth.security import create_access_token
from leadradar_core.main import create_app
from leadradar_core.settings import settings


@pytest.fixture
def client() -> AsyncIterator[TestClient]:
    settings.ENV = "test"
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def admin_headers() -> dict[str, str]:
    principal = Principal(
        user_id=settings.DEFAULT_ORG_ID,
        org_id=settings.DEFAULT_ORG_ID,
        email="admin@leadradar.ai",
        role="admin",
    )
    token = create_access_token(principal)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def sales_headers() -> dict[str, str]:
    principal = Principal(
        user_id=settings.DEFAULT_ORG_ID,
        org_id=settings.DEFAULT_ORG_ID,
        email="sales@leadradar.ai",
        role="sales",
    )
    token = create_access_token(principal)
    return {"Authorization": f"Bearer {token}"}


def test_users_admin_access_control(
    client: TestClient, admin_headers: dict[str, str], sales_headers: dict[str, str]
) -> None:
    # 1. Anonymous forbidden
    anon_res = client.get("/api/v1/auth/users")
    assert anon_res.status_code == 401

    # 2. Sales forbidden
    sales_res = client.get("/api/v1/auth/users", headers=sales_headers)
    assert sales_res.status_code == 403

    # 3. Admin authorized
    admin_res = client.get("/api/v1/auth/users", headers=admin_headers)
    assert admin_res.status_code == 200
    assert isinstance(admin_res.json(), list)


def test_refresh_follows_the_user_row(client: TestClient, admin_headers: dict[str, str]) -> None:
    """A refresh re-reads the user: a new role lands in the next token, a deactivated user gets 401."""
    from uuid import uuid4

    from leadradar_auth.security import decode_access_token

    email = f"refresh-{uuid4().hex[:10]}@leadradar.ai"
    created = client.post(
        "/api/v1/auth/users",
        json={"email": email, "password": "refresh-test-password", "role": "sales"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    login = client.post("/api/v1/auth/login", json={"email": email, "password": "refresh-test-password"})
    assert login.status_code == 200, login.text
    user_headers = {"Authorization": f"Bearer {login.json()['access']}"}
    client.cookies.clear()  # the cookie would win over the admin's bearer token below

    promoted = client.patch(f"/api/v1/auth/users/{user_id}", json={"role": "admin"}, headers=admin_headers)
    assert promoted.status_code == 200, promoted.text
    refreshed = client.post("/api/v1/auth/refresh", headers=user_headers)
    assert refreshed.status_code == 200, refreshed.text
    assert decode_access_token(refreshed.json()["access"])["role"] == "admin"
    client.cookies.clear()

    disabled = client.patch(f"/api/v1/auth/users/{user_id}", json={"is_active": False}, headers=admin_headers)
    assert disabled.status_code == 200, disabled.text
    assert client.post("/api/v1/auth/refresh", headers=user_headers).status_code == 401


def test_deactivation_and_role_change_apply_to_the_current_token(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    """The token a user already holds follows the user row: no waiting for it to expire."""
    from uuid import uuid4

    email = f"active-{uuid4().hex[:10]}@leadradar.ai"
    created = client.post(
        "/api/v1/auth/users",
        json={"email": email, "password": "active-test-password", "role": "admin"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "active-test-password"})
    assert login.status_code == 200, login.text
    user_headers = {"Authorization": f"Bearer {login.json()['access']}"}
    client.cookies.clear()  # the cookie would win over the bearer tokens below

    assert client.get("/api/v1/auth/users", headers=user_headers).status_code == 200

    demoted = client.patch(f"/api/v1/auth/users/{user_id}", json={"role": "sales"}, headers=admin_headers)
    assert demoted.status_code == 200, demoted.text
    assert client.get("/api/v1/auth/users", headers=user_headers).status_code == 403
    assert client.get("/api/v1/auth/me", headers=user_headers).json()["role"] == "sales"

    disabled = client.patch(f"/api/v1/auth/users/{user_id}", json={"is_active": False}, headers=admin_headers)
    assert disabled.status_code == 200, disabled.text
    assert client.get("/api/v1/auth/me", headers=user_headers).status_code == 401
    assert client.get("/api/v1/leads", headers=user_headers).status_code == 401


def test_token_of_a_missing_user_is_refused(client: TestClient) -> None:
    """A validly signed token whose user row does not exist (deleted, or minted elsewhere) gets 401."""
    from uuid import uuid4

    import leadradar_auth.security as auth_security

    ghost = Principal(
        user_id=uuid4(), org_id=settings.DEFAULT_ORG_ID, email="ghost@leadradar.ai", role="admin"
    )
    token = auth_security.create_access_token_without_user(ghost)
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
