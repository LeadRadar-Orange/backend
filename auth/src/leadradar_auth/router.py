from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from leadradar_auth.dependencies import configure_user_lookup, get_current_principal, require_roles
from leadradar_auth.domains import (
    DomainConflictError,
    EmailDomainNotAllowedError,
    InvalidEmailDomainError,
)
from leadradar_auth.google import (
    GoogleOAuthClient,
    GoogleOAuthError,
    GoogleRedirectNotAllowedError,
    GoogleStateError,
    build_google_authorize_url,
    create_oauth_state,
    get_google_oauth_client,
    is_google_configured,
    parse_allowed_redirects,
    resolve_redirect_target,
    verify_oauth_state,
)
from leadradar_auth.schemas import (
    LoginIn,
    LoginResponse,
    OrgDomainsOut,
    OrgDomainsUpdate,
    Principal,
    TokenResponse,
    UserCreate,
    UserOut,
    UserUpdate,
)
from leadradar_auth.security import create_access_token
from leadradar_auth.service import AuthService
from leadradar_auth.settings import auth_settings

# In-memory login rate limiter (per process): (ip, email) -> timestamps of failed attempts
_login_attempts: dict[tuple[str, str], list[datetime]] = defaultdict(list)


def _rate_window() -> timedelta:
    return timedelta(seconds=auth_settings.LOGIN_RATE_WINDOW_S)


def _check_rate_limit(ip: str, email: str) -> None:
    now = datetime.now(UTC)
    key = (ip, email.strip().lower())
    attempts = [t for t in _login_attempts[key] if now - t < _rate_window()]
    if attempts:
        _login_attempts[key] = attempts
    else:
        _login_attempts.pop(key, None)
    if len(attempts) >= auth_settings.LOGIN_RATE_LIMIT:
        retry_after = max(1, int((attempts[0] + _rate_window() - now).total_seconds()) + 1)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def _record_attempt(ip: str, email: str) -> None:
    now = datetime.now(UTC)
    key = (ip, email.strip().lower())
    _login_attempts[key].append(now)


def _clear_attempts(ip: str, email: str) -> None:
    _login_attempts.pop((ip, email.strip().lower()), None)


def reset_login_rate_limit() -> None:
    """Forget all recorded login attempts (tests, admin tooling)."""
    _login_attempts.clear()


def _clear_state_cookie_header() -> str:
    secure = "; Secure" if auth_settings.COOKIE_SECURE else ""
    return f"{auth_settings.GOOGLE_STATE_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}"


def _fail_google_login() -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid_credentials",
        headers={"Set-Cookie": _clear_state_cookie_header()},
    )


def create_auth_router(
    get_session: Callable[[], AsyncIterator[AsyncSession]],
    *,
    default_google_redirects: Sequence[str] = (),
) -> APIRouter:
    configure_user_lookup(get_session)
    router = APIRouter(prefix="/auth", tags=["auth"])

    @router.post("/login", response_model=LoginResponse)
    async def login(
        login_in: LoginIn,
        request: Request,
        response: Response,
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> LoginResponse:
        client_ip = request.client.host if request.client else "127.0.0.1"
        _check_rate_limit(client_ip, login_in.email)

        service = AuthService(session)
        result = await service.authenticate(login_in.email, login_in.password)
        if not result:
            _record_attempt(client_ip, login_in.email)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid_credentials",
            )

        _clear_attempts(client_ip, login_in.email)
        user, principal = result
        token = create_access_token(principal)

        response.set_cookie(
            key=auth_settings.COOKIE_NAME,
            value=token,
            max_age=auth_settings.ACCESS_TTL_MIN * 60,
            httponly=True,
            secure=bool(auth_settings.COOKIE_SECURE),
            samesite="lax",
            path="/",
        )

        return LoginResponse(
            user=UserOut.model_validate(user),
            access=token,
            refresh=token,
            role=user.role,
        )

    @router.post("/token", response_model=TokenResponse)
    async def token_login(
        form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
        request: Request,
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> TokenResponse:
        client_ip = request.client.host if request.client else "127.0.0.1"
        _check_rate_limit(client_ip, form_data.username)

        service = AuthService(session)
        result = await service.authenticate(form_data.username, form_data.password)
        if not result:
            _record_attempt(client_ip, form_data.username)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid_credentials",
            )

        _clear_attempts(client_ip, form_data.username)
        _, principal = result
        token = create_access_token(principal)
        return TokenResponse(access_token=token, token_type="bearer")

    @router.post("/refresh", response_model=LoginResponse)
    async def refresh(
        request: Request,
        response: Response,
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> LoginResponse:
        service = AuthService(session)
        user = await service.get_by_id(principal.user_id)
        # A deactivated or deleted user must not be able to extend the session, and a role changed by an
        # admin takes effect at the next refresh instead of living on in the old token.
        if not user or not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
        principal = Principal(
            user_id=user.id,
            org_id=user.org_id,
            email=user.email,
            role=user.role,  # type: ignore[arg-type]
            full_name=user.full_name,
        )
        token = create_access_token(principal)
        response.set_cookie(
            key=auth_settings.COOKIE_NAME,
            value=token,
            max_age=auth_settings.ACCESS_TTL_MIN * 60,
            httponly=True,
            secure=bool(auth_settings.COOKIE_SECURE),
            samesite="lax",
            path="/",
        )
        return LoginResponse(
            user=UserOut.model_validate(user),
            access=token,
            refresh=token,
            role=user.role,
        )

    @router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
    async def logout(response: Response) -> None:
        response.delete_cookie(
            key=auth_settings.COOKIE_NAME,
            path="/",
            httponly=True,
            secure=bool(auth_settings.COOKIE_SECURE),
            samesite="lax",
        )

    @router.get("/me", response_model=UserOut)
    async def get_me(
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> UserOut:
        service = AuthService(session)
        user = await service.get_by_id(principal.user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )
        return UserOut.model_validate(user)

    # Admin endpoints
    @router.get(
        "/users",
        response_model=list[UserOut],
        dependencies=[Depends(require_roles("admin"))],
    )
    async def list_users(
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> list[UserOut]:
        service = AuthService(session)
        users = await service.list_users(principal.org_id)
        return [UserOut.model_validate(u) for u in users]

    @router.post(
        "/users",
        response_model=UserOut,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_roles("admin"))],
    )
    async def create_user(
        user_in: UserCreate,
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> UserOut:
        service = AuthService(session)
        scoped_user = user_in.model_copy(update={"org_id": principal.org_id})
        try:
            user = await service.create_user(scoped_user)
            return UserOut.model_validate(user)
        except EmailDomainNotAllowedError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            ) from e
        except InvalidEmailDomainError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            ) from e
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            ) from e

    @router.patch(
        "/users/{id}",
        response_model=UserOut,
        dependencies=[Depends(require_roles("admin"))],
    )
    async def update_user(
        id: UUID,
        update_in: UserUpdate,
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> UserOut:
        service = AuthService(session)
        updated = await service.update_user(id, update_in, org_id=principal.org_id)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )
        return UserOut.model_validate(updated)

    @router.get(
        "/domains",
        response_model=OrgDomainsOut,
        dependencies=[Depends(require_roles("admin"))],
    )
    async def list_org_domains(
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> OrgDomainsOut:
        service = AuthService(session)
        return OrgDomainsOut(domains=await service.list_domains(principal.org_id))

    @router.put(
        "/domains",
        response_model=OrgDomainsOut,
        dependencies=[Depends(require_roles("admin"))],
    )
    async def replace_org_domains(
        body: OrgDomainsUpdate,
        principal: Annotated[Principal, Depends(get_current_principal)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> OrgDomainsOut:
        service = AuthService(session)
        try:
            domains = await service.replace_domains(principal.org_id, body.domains)
        except DomainConflictError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            ) from e
        except InvalidEmailDomainError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(e),
            ) from e
        return OrgDomainsOut(domains=domains)

    @router.get("/google/login")
    async def google_login(redirect_to: str | None = None) -> RedirectResponse:
        if not is_google_configured(auth_settings):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Google sign-in is not configured",
            )
        allowlist = parse_allowed_redirects(auth_settings.GOOGLE_ALLOWED_REDIRECTS, default_google_redirects)
        try:
            target = resolve_redirect_target(redirect_to, allowlist)
        except GoogleRedirectNotAllowedError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="redirect_not_allowed",
            ) from e

        state_token, nonce = create_oauth_state(target, settings=auth_settings)
        res = RedirectResponse(
            url=build_google_authorize_url(state_token, settings=auth_settings),
            status_code=status.HTTP_302_FOUND,
        )
        res.set_cookie(
            key=auth_settings.GOOGLE_STATE_COOKIE_NAME,
            value=nonce,
            max_age=auth_settings.GOOGLE_STATE_TTL_S,
            httponly=True,
            secure=bool(auth_settings.COOKIE_SECURE),
            samesite="lax",
            path="/",
        )
        return res

    @router.get("/google/callback")
    async def google_callback(
        request: Request,
        session: Annotated[AsyncSession, Depends(get_session)],
        google_client: Annotated[GoogleOAuthClient, Depends(get_google_oauth_client)],
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        if not is_google_configured(auth_settings):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Google sign-in is not configured",
            )
        if error or not code or not state:
            _fail_google_login()

        cookie_nonce = request.cookies.get(auth_settings.GOOGLE_STATE_COOKIE_NAME)
        try:
            raw_redirect = verify_oauth_state(state, cookie_nonce, settings=auth_settings)
        except GoogleStateError:
            _fail_google_login()

        allowlist = parse_allowed_redirects(auth_settings.GOOGLE_ALLOWED_REDIRECTS, default_google_redirects)
        try:
            redirect_target = resolve_redirect_target(raw_redirect, allowlist)
        except GoogleRedirectNotAllowedError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="redirect_not_allowed",
                headers={"Set-Cookie": _clear_state_cookie_header()},
            ) from e

        try:
            userinfo = await google_client.exchange_code(code, redirect_uri=auth_settings.GOOGLE_REDIRECT_URI)
        except GoogleOAuthError:
            _fail_google_login()

        if not userinfo.email_verified or not userinfo.email.strip():
            _fail_google_login()

        result = await AuthService(session).authenticate_verified_email(userinfo.email)
        if result is None:
            _fail_google_login()

        _user, principal = result
        token = create_access_token(principal)
        res = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
        res.set_cookie(
            key=auth_settings.COOKIE_NAME,
            value=token,
            max_age=auth_settings.ACCESS_TTL_MIN * 60,
            httponly=True,
            secure=bool(auth_settings.COOKIE_SECURE),
            samesite="lax",
            path="/",
        )
        res.delete_cookie(
            key=auth_settings.GOOGLE_STATE_COOKIE_NAME,
            path="/",
            httponly=True,
            secure=bool(auth_settings.COOKIE_SECURE),
            samesite="lax",
        )
        return res

    return router
