"""Operator approval of a pending company registration request into a new organization."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from leadradar_auth import AuthService, UserAccount, UserCreate, extract_email_domain
from leadradar_core.modules.accounts.models import Org
from leadradar_core.modules.accounts.orgs import create_organization
from leadradar_core.modules.signup.models import RegistrationRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class ApprovalResult:
    request: RegistrationRequest
    org: Org
    user: UserAccount
    domains: list[str]


async def approve_registration_request(
    session: AsyncSession,
    request_id: UUID,
    password: str,
) -> ApprovalResult:
    """Atomically approve a pending request into an empty org, first admin, and single-domain allowlist."""
    if not password:
        raise ValueError("Password must not be empty")

    req = (
        await session.execute(
            select(RegistrationRequest).where(RegistrationRequest.id == request_id).with_for_update()
        )
    ).scalar_one_or_none()
    if req is None:
        raise LookupError(f"Registration request '{request_id}' not found")
    if req.status != "pending":
        raise ValueError(f"Registration request '{request_id}' is already {req.status}")

    domain = extract_email_domain(req.work_email)
    try:
        org = await create_organization(session, req.company_name, commit=False)
        auth_service = AuthService(session)
        domains = await auth_service.replace_domains(org.id, [domain], commit=False)
        user = await auth_service.create_user(
            UserCreate(
                email=req.work_email,
                password=password,
                full_name=req.contact_name,
                role="admin",
                org_id=org.id,
            ),
            check_domain=True,
            commit=False,
        )
        req.status = "approved"
        req.approved_org_id = org.id
        req.approved_user_id = user.id
        req.approved_at = datetime.now(UTC)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return ApprovalResult(request=req, org=org, user=user, domains=domains)
