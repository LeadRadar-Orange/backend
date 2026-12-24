"""Organization account creation, lookup, and organization-scoped user provisioning."""

from uuid import UUID, uuid4

from leadradar_auth import AuthService, Role, UserAccount, UserCreate
from leadradar_core.modules.accounts.models import Org
from leadradar_core.settings import settings
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_ORG_NAME = "LeadRadar Main Org"
MAX_ORG_NAME_LEN = 255


async def create_organization(
    session: AsyncSession,
    name: str,
    *,
    org_id: UUID | None = None,
    commit: bool = True,
) -> Org:
    """Create a standalone empty organization without copying anything from another tenant."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Organization name must not be empty")
    if len(cleaned) > MAX_ORG_NAME_LEN:
        raise ValueError("Organization name must be at most 255 characters")

    oid = org_id or uuid4()
    org = Org(id=oid, org_id=oid, name=cleaned)
    session.add(org)
    await session.flush()
    if commit:
        await session.commit()
    return org


async def get_organization(session: AsyncSession, org_id: UUID) -> Org | None:
    """Return an organization by UUID, or None if it does not exist."""
    return await session.get(Org, org_id)


async def list_organizations(session: AsyncSession) -> list[Org]:
    """List all organizations ordered oldest-first."""
    stmt = select(Org).order_by(Org.created_at.asc(), Org.id.asc())
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def ensure_default_organization(
    session: AsyncSession,
    *,
    name: str = DEFAULT_ORG_NAME,
    commit: bool = True,
) -> tuple[Org, bool]:
    """Return the seeded default organization, creating it if absent."""
    existing = await session.get(Org, settings.DEFAULT_ORG_ID)
    if existing is not None:
        return existing, False
    org = await create_organization(session, name, org_id=settings.DEFAULT_ORG_ID, commit=commit)
    return org, True


async def create_organization_user(
    session: AsyncSession,
    org_id: UUID,
    *,
    email: str,
    password: str,
    role: Role = "sales",
    full_name: str | None = None,
    check_domain: bool = False,
) -> UserAccount:
    """Create a user belonging strictly to `org_id` after verifying the organization exists."""
    org = await session.get(Org, org_id)
    if org is None:
        raise ValueError(f"Organization '{org_id}' not found")
    return await AuthService(session).create_user(
        UserCreate(
            email=email,
            password=password,
            role=role,
            full_name=full_name,
            org_id=org.id,
        ),
        check_domain=check_domain,
    )
