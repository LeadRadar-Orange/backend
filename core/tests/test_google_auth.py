"""Google OAuth sign-in tests (LeadRadar-Orange/backend#15):

- Authorization-code flow with signed state JWT + HttpOnly state cookie and verified email.
- Active existing user in an allowed domain receives the `lr_session` cookie and `GET /auth/me` works.
- Unknown email, unverified email, inactive user, or unlisted domain returns the same 401
  `invalid_credentials` failure as a bad password, sets no session cookie, and creates no user row.
- Redirect target is validated against an allowlist and refused if outside.
- Missing Google configuration returns 503 Service Unavailable.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from leadradar_auth import (
    AuthService,
    GoogleUserInfo,
    UserAccount,
    auth_settings,
    get_google_oauth_client,
    reset_login_rate_limit,
)
from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.main import create_app
from leadradar_core.modules.accounts.orgs import create_organization, create_organization_user
from leadradar_core.settings import settings
from sqlalchemy import func, select, update


@dataclass
class FakeGoogleOAuthClient:
    userinfo: GoogleUserInfo
    seen_codes: list[tuple[str, str]]

    async def exchange_code(self, code: str, *, redirect_uri: str) -> GoogleUserInfo:
        self.seen_codes.append((code, redirect_uri))
        return self.userinfo


@pytest.fixture(autouse=True)
async def fresh_engine() -> AsyncIterator[None]:
    await engine.dispose()
    yield
    await engine.dispose()


@pytest.fixture
def google_oauth(monkeypatch: pytest.MonkeyPatch) -> FakeGoogleOAuthClient:
    fake = FakeGoogleOAuthClient(
        userinfo=GoogleUserInfo(email="nobody@example.com", email_verified=True, sub="sub-0"),
        seen_codes=[],
    )
    monkeypatch.setattr(auth_settings, "GOOGLE_CLIENT_ID", "test-google-client-id")
    monkeypatch.setattr(auth_settings, "GOOGLE_CLIENT_SECRET", "test-google-client-secret")
    monkeypatch.setattr(
        auth_settings,
        "GOOGLE_REDIRECT_URI",
        "http://localhost:8000/api/v1/auth/google/callback",
    )
    monkeypatch.setattr(
        auth_settings,
        "GOOGLE_ALLOWED_REDIRECTS",
        "http://localhost:3000/prospects,http://localhost:3000/welcome",
    )
    return fake


@pytest.fixture
async def client(google_oauth: FakeGoogleOAuthClient) -> AsyncIterator[httpx.AsyncClient]:
    settings.ENV = "test"
    reset_login_rate_limit()
    app = create_app()
    app.dependency_overrides[get_google_oauth_client] = lambda: google_oauth
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
    reset_login_rate_limit()


async def _start_google_flow(client: httpx.AsyncClient, redirect_to: str | None = None) -> str:
    client.cookies.clear()
    params = {"redirect_to": redirect_to} if redirect_to is not None else {}
    res = await client.get("/api/v1/auth/google/login", params=params, follow_redirects=False)
    assert res.status_code == 302, res.text
    assert auth_settings.GOOGLE_STATE_COOKIE_NAME in res.cookies

    auth_url = urlsplit(res.headers["location"])
    assert f"{auth_url.scheme}://{auth_url.netloc}{auth_url.path}" == auth_settings.GOOGLE_AUTH_URL
    query = parse_qs(auth_url.query)
    assert query["client_id"] == ["test-google-client-id"]
    assert query["redirect_uri"] == [auth_settings.GOOGLE_REDIRECT_URI]
    assert query["response_type"] == ["code"]
    return query["state"][0]


async def test_google_sign_in_sets_session_cookie_and_authenticates_me(
    client: httpx.AsyncClient, google_oauth: FakeGoogleOAuthClient
) -> None:
    suffix = uuid4().hex[:8]
    domain = f"google-org-{suffix}.com"
    email = f"alice-{suffix}@{domain}"

    async with async_session_factory() as session:
        org = await create_organization(session, f"Google Org {suffix}")
        await AuthService(session).replace_domains(org.id, [domain])
        user = await create_organization_user(
            session, org.id, email=email, password="initial-password-123", role="admin", full_name="Alice G"
        )

    google_oauth.userinfo = GoogleUserInfo(
        email=email.upper(),
        email_verified=True,
        sub="google-sub-1",
        name="Alice G",
    )

    state = await _start_google_flow(client, redirect_to="http://localhost:3000/welcome")
    cb = await client.get(
        "/api/v1/auth/google/callback",
        params={"code": "auth-code-ok", "state": state},
        follow_redirects=False,
    )
    assert cb.status_code == 302, cb.text
    assert cb.headers["location"] == "http://localhost:3000/welcome"
    assert google_oauth.seen_codes == [("auth-code-ok", auth_settings.GOOGLE_REDIRECT_URI)]

    session_cookie = cb.cookies.get(auth_settings.COOKIE_NAME)
    assert session_cookie
    assert not cb.cookies.get(auth_settings.GOOGLE_STATE_COOKIE_NAME)

    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["id"] == str(user.id)
    assert me.json()["org_id"] == str(org.id)
    assert me.json()["email"] == email


async def test_google_sign_in_rejections_match_bad_password_and_create_no_users(
    client: httpx.AsyncClient, google_oauth: FakeGoogleOAuthClient
) -> None:
    suffix = uuid4().hex[:8]
    allowed_domain = f"allowed-{suffix}.com"
    unlisted_domain = f"unlisted-{suffix}.com"
    active_email = f"active-{suffix}@{allowed_domain}"
    inactive_email = f"inactive-{suffix}@{allowed_domain}"
    unlisted_email = f"member-{suffix}@{unlisted_domain}"
    unknown_email = f"unknown-{suffix}@{allowed_domain}"

    async with async_session_factory() as session:
        org = await create_organization(session, f"Strict Org {suffix}")
        await AuthService(session).replace_domains(org.id, [allowed_domain])
        await create_organization_user(session, org.id, email=active_email, password="pw-12345", role="sales")
        inactive = await create_organization_user(
            session, org.id, email=inactive_email, password="pw-12345", role="sales"
        )
        await create_organization_user(
            session, org.id, email=unlisted_email, password="pw-12345", role="sales"
        )
        await session.execute(
            update(UserAccount).where(UserAccount.id == inactive.id).values(is_active=False)
        )
        await session.commit()
        before_users = await session.scalar(
            select(func.count()).select_from(UserAccount).where(UserAccount.org_id == org.id)
        )

    bad_pw = await client.post(
        "/api/v1/auth/login",
        json={"email": active_email, "password": "wrong-password"},
    )
    assert bad_pw.status_code == 401
    expected_error_code = bad_pw.json()["error"]["code"]

    cases = [
        GoogleUserInfo(email=unknown_email, email_verified=True),
        GoogleUserInfo(email=active_email, email_verified=False),
        GoogleUserInfo(email=inactive_email, email_verified=True),
        GoogleUserInfo(email=unlisted_email, email_verified=True),
    ]
    for info in cases:
        google_oauth.userinfo = info
        state = await _start_google_flow(client)
        res = await client.get(
            "/api/v1/auth/google/callback",
            params={"code": "auth-code", "state": state},
            follow_redirects=False,
        )
        assert res.status_code == 401, f"Expected 401 for {info}, got {res.status_code}: {res.text}"
        assert res.json()["error"]["code"] == expected_error_code
        assert auth_settings.COOKIE_NAME not in res.cookies
        assert (await client.get("/api/v1/auth/me")).status_code == 401

    async with async_session_factory() as session:
        after_users = await session.scalar(
            select(func.count()).select_from(UserAccount).where(UserAccount.org_id == org.id)
        )
        assert after_users == before_users


async def test_google_sign_in_refuses_bad_state_bad_redirect_and_unconfigured(
    client: httpx.AsyncClient,
    google_oauth: FakeGoogleOAuthClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Redirect target outside allowlist is rejected before redirecting to Google.
    for bad_redirect in (
        "https://evil.example/phish",
        "//evil.example/phish",
        "http://localhost:3000/other-path",
    ):
        bad_res = await client.get(
            "/api/v1/auth/google/login",
            params={"redirect_to": bad_redirect},
            follow_redirects=False,
        )
        assert bad_res.status_code == 400
        assert bad_res.json()["error"]["code"] == "redirect_not_allowed"

    # 2. Tampered state, missing state cookie, or Google error=access_denied fails with 401 and no cookie.
    state = await _start_google_flow(client)
    wrong_state = await client.get(
        "/api/v1/auth/google/callback",
        params={"code": "ok", "state": f"{state}tampered"},
        follow_redirects=False,
    )
    assert wrong_state.status_code == 401
    assert wrong_state.json()["error"]["code"] == "invalid_credentials"
    assert auth_settings.COOKIE_NAME not in wrong_state.cookies

    state = await _start_google_flow(client)
    client.cookies.clear()
    no_cookie = await client.get(
        "/api/v1/auth/google/callback",
        params={"code": "ok", "state": state},
        follow_redirects=False,
    )
    assert no_cookie.status_code == 401
    assert auth_settings.COOKIE_NAME not in no_cookie.cookies

    state = await _start_google_flow(client)
    denied = await client.get(
        "/api/v1/auth/google/callback",
        params={"error": "access_denied", "state": state},
        follow_redirects=False,
    )
    assert denied.status_code == 401
    assert auth_settings.COOKIE_NAME not in denied.cookies

    # 3. Unconfigured Google client credentials returns 503.
    monkeypatch.setattr(auth_settings, "GOOGLE_CLIENT_ID", "")
    assert (await client.get("/api/v1/auth/google/login", follow_redirects=False)).status_code == 503
    assert (
        await client.get("/api/v1/auth/google/callback", params={"code": "ok", "state": "s"})
    ).status_code == 503
