"""Public company registration request endpoints."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from leadradar_core.db.session import get_unscoped_db_session
from leadradar_core.modules.signup.models import RegistrationRequest
from leadradar_core.modules.signup.schemas import RegistrationRequestCreate, RegistrationRequestOut
from leadradar_core.settings import settings
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/signup", tags=["signup"])

_signup_attempts: dict[str, list[datetime]] = defaultdict(list)


def reset_signup_rate_limit() -> None:
    """Forget recorded public registration submissions (tests, tooling)."""
    _signup_attempts.clear()


def _check_and_record_rate_limit(ip: str) -> None:
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=settings.SIGNUP_RATE_WINDOW_S)
    attempts = [ts for ts in _signup_attempts[ip] if ts > cutoff]
    if len(attempts) >= settings.SIGNUP_RATE_LIMIT:
        _signup_attempts[ip] = attempts
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="rate_limited",
            headers={"Retry-After": str(settings.SIGNUP_RATE_WINDOW_S)},
        )
    attempts.append(now)
    _signup_attempts[ip] = attempts


@router.post("/requests", response_model=RegistrationRequestOut, status_code=status.HTTP_201_CREATED)
async def create_registration_request(
    body: RegistrationRequestCreate,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_unscoped_db_session)],
) -> RegistrationRequestOut:
    """Store a pending company registration request without creating a user, organization, or session."""
    client_ip = request.client.host if request.client else "127.0.0.1"
    _check_and_record_rate_limit(client_ip)

    row = RegistrationRequest(
        company_name=body.company_name,
        country=body.country,
        contact_name=body.contact_name,
        work_email=body.work_email.strip().lower(),
        phone=body.phone,
        note=body.note,
        status="pending",
    )
    session.add(row)
    await session.commit()
    return RegistrationRequestOut()
