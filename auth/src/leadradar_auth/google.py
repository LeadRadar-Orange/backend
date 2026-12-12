"""Google OAuth authorization-code flow helpers for LeadRadar Auth."""

import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from leadradar_auth.settings import AuthSettings, auth_settings

OAUTH_HTTP_TIMEOUT_S = 10.0


class GoogleOAuthError(RuntimeError):
    """Raised when exchanging an authorization code or fetching Google userinfo fails."""


class GoogleRedirectNotAllowedError(ValueError):
    """Raised when the requested post-login redirect target is outside the allowlist."""


class GoogleStateError(ValueError):
    """Raised when the OAuth state token or state cookie is missing, expired, or invalid."""


@dataclass(frozen=True)
class GoogleUserInfo:
    email: str
    email_verified: bool
    sub: str | None = None
    name: str | None = None


class GoogleOAuthClient(Protocol):
    async def exchange_code(self, code: str, *, redirect_uri: str) -> GoogleUserInfo: ...


class HttpxGoogleOAuthClient:
    """Exchanges an authorization code with Google's token endpoint and loads OIDC userinfo."""

    def __init__(
        self, settings: AuthSettings = auth_settings, *, timeout_s: float = OAUTH_HTTP_TIMEOUT_S
    ) -> None:
        self._settings = settings
        self._timeout_s = timeout_s

    async def exchange_code(self, code: str, *, redirect_uri: str) -> GoogleUserInfo:
        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            try:
                token_res = await client.post(
                    self._settings.GOOGLE_TOKEN_URL,
                    data={
                        "code": code,
                        "client_id": self._settings.GOOGLE_CLIENT_ID,
                        "client_secret": self._settings.GOOGLE_CLIENT_SECRET,
                        "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code",
                    },
                )
            except httpx.HTTPError as exc:
                raise GoogleOAuthError(f"Failed to contact Google token endpoint: {exc}") from exc

            if token_res.status_code != 200:
                raise GoogleOAuthError(f"Google token endpoint returned {token_res.status_code}")
            try:
                token_data = token_res.json()
            except ValueError as exc:
                raise GoogleOAuthError("Google token response was not valid JSON") from exc

            access_token = token_data.get("access_token") if isinstance(token_data, dict) else None
            if not isinstance(access_token, str) or not access_token:
                raise GoogleOAuthError("Google token response missing access_token")

            try:
                userinfo_res = await client.get(
                    self._settings.GOOGLE_USERINFO_URL,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            except httpx.HTTPError as exc:
                raise GoogleOAuthError(f"Failed to contact Google userinfo endpoint: {exc}") from exc

            if userinfo_res.status_code != 200:
                raise GoogleOAuthError(f"Google userinfo endpoint returned {userinfo_res.status_code}")
            try:
                info = userinfo_res.json()
            except ValueError as exc:
                raise GoogleOAuthError("Google userinfo response was not valid JSON") from exc

        if not isinstance(info, dict):
            raise GoogleOAuthError("Google userinfo response must be a JSON object")
        email = info.get("email")
        if not isinstance(email, str) or not email.strip():
            raise GoogleOAuthError("Google userinfo missing email")

        sub = info.get("sub")
        name = info.get("name")
        return GoogleUserInfo(
            email=email.strip(),
            email_verified=info.get("email_verified") is True,
            sub=sub if isinstance(sub, str) else None,
            name=name if isinstance(name, str) else None,
        )


def is_google_configured(settings: AuthSettings = auth_settings) -> bool:
    return bool(
        settings.GOOGLE_CLIENT_ID.strip()
        and settings.GOOGLE_CLIENT_SECRET.strip()
        and settings.GOOGLE_REDIRECT_URI.strip()
    )


def _is_valid_redirect_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    if parts.username is not None or parts.password is not None or parts.fragment:
        return False
    return True


def parse_allowed_redirects(raw: str, fallback: Sequence[str] = ()) -> tuple[str, ...]:
    candidates = (
        [item.strip() for item in raw.split(",") if item.strip()]
        if raw.strip()
        else [item.strip() for item in fallback if item.strip()]
    )
    valid = [url for url in candidates if _is_valid_redirect_url(url)]
    return tuple(dict.fromkeys(valid))


def resolve_redirect_target(requested: str | None, allowlist: Sequence[str]) -> str:
    if not allowlist:
        raise GoogleRedirectNotAllowedError("Redirect target is not allowed")
    if requested is None or not requested.strip():
        return allowlist[0]
    candidate = requested.strip()
    if candidate not in allowlist:
        raise GoogleRedirectNotAllowedError("Redirect target is not allowed")
    return candidate


def create_oauth_state(redirect_target: str, *, settings: AuthSettings = auth_settings) -> tuple[str, str]:
    nonce = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    expire = now + timedelta(seconds=settings.GOOGLE_STATE_TTL_S)
    payload = {
        "purpose": "google_oauth_state",
        "nonce": nonce,
        "redirect": redirect_target,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
        "iss": settings.ISSUER,
        "aud": settings.AUDIENCE,
    }
    state_token = jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALG)
    return state_token, nonce


def verify_oauth_state(
    state_token: str,
    cookie_nonce: str | None,
    *,
    settings: AuthSettings = auth_settings,
) -> str:
    if not state_token or not cookie_nonce:
        raise GoogleStateError("Missing OAuth state or state cookie")
    try:
        payload = jwt.decode(
            state_token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALG],
            issuer=settings.ISSUER,
            audience=settings.AUDIENCE,
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise GoogleStateError("Invalid or expired OAuth state") from exc

    if payload.get("purpose") != "google_oauth_state":
        raise GoogleStateError("Invalid OAuth state purpose")
    nonce = payload.get("nonce")
    redirect_target = payload.get("redirect")
    if not isinstance(nonce, str) or not isinstance(redirect_target, str):
        raise GoogleStateError("Malformed OAuth state payload")
    if not secrets.compare_digest(nonce, cookie_nonce):
        raise GoogleStateError("OAuth state nonce mismatch")
    return redirect_target


def build_google_authorize_url(state: str, *, settings: AuthSettings = auth_settings) -> str:
    query = urlencode(
        {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "redirect_uri": settings.GOOGLE_REDIRECT_URI,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
    )
    return f"{settings.GOOGLE_AUTH_URL}?{query}"


def get_google_oauth_client() -> GoogleOAuthClient:
    return HttpxGoogleOAuthClient(auth_settings)
