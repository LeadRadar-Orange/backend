from collections.abc import AsyncIterator, Callable
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from leadradar_auth.models import UserAccount
from leadradar_auth.schemas import Principal, Role
from leadradar_auth.security import decode_access_token
from leadradar_auth.settings import auth_settings

bearer_scheme = HTTPBearer(auto_error=False)

SessionProvider = Callable[[], AsyncIterator[AsyncSession]]
_session_provider: SessionProvider | None = None


def configure_user_lookup(get_session: SessionProvider) -> None:
    """Where get_current_principal reads users from; create_auth_router calls this with the host's session."""
    global _session_provider
    _session_provider = get_session


async def _load_principal(user_id: UUID) -> Principal | None:
    """The user as stored now, or None when the row is gone or deactivated.

    A short session of its own instead of a request dependency: SSE endpoints keep their dependencies open for
    the whole stream, and one pooled connection per open stream just for this lookup would drain the pool.
    """
    if _session_provider is None:
        raise RuntimeError(
            "leadradar_auth: call create_auth_router(get_session) before authenticating requests"
        )
    sessions = _session_provider()
    session = await anext(sessions)
    try:
        user = await session.get(UserAccount, user_id)
        if user is None or not user.is_active:
            return None
        return Principal(
            user_id=user.id,
            org_id=user.org_id,
            email=user.email,
            role=user.role,  # type: ignore[arg-type]
            full_name=user.full_name,
        )
    finally:
        await sessions.aclose()


async def get_current_principal(
    request: Request,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)] = None,
) -> Principal:
    token: str | None = None

    # 1. Try cookie first (primary for web SPA)
    cookie_token = request.cookies.get(auth_settings.COOKIE_NAME)
    if cookie_token:
        token = cookie_token
    elif bearer and bearer.credentials:
        token = bearer.credentials

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = decode_access_token(token)
        user_id = UUID(payload["sub"])
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from e

    # The token only proves who signed in. Whether the account is still active, and with which role and
    # organisation, comes from the database on every request, so deactivating a user or changing their role
    # takes effect at once instead of when the token expires (up to AUTH_ACCESS_TTL_MIN later).
    principal = await _load_principal(user_id)
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled or no longer exists",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def require_roles(*allowed_roles: Role):
    async def role_checker(
        principal: Annotated[Principal, Depends(get_current_principal)],
    ) -> Principal:
        if principal.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Operation not permitted for role '{principal.role}'",
            )
        return principal

    return role_checker
