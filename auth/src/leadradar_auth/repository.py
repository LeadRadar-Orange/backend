from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from leadradar_auth.models import OrgEmailDomain, UserAccount


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_email(self, email: str) -> UserAccount | None:
        stmt = select(UserAccount).where(UserAccount.email == email.strip().lower())
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_by_id(self, user_id: UUID, *, org_id: UUID | None = None) -> UserAccount | None:
        stmt = select(UserAccount).where(UserAccount.id == user_id)
        if org_id is not None:
            stmt = stmt.where(UserAccount.org_id == org_id)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def list_by_org(self, org_id: UUID) -> list[UserAccount]:
        stmt = select(UserAccount).where(UserAccount.org_id == org_id).order_by(UserAccount.created_at.desc())
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def create(self, user: UserAccount) -> UserAccount:
        self.session.add(user)
        await self.session.flush()
        return user

    async def update_last_login(self, user_id: UUID) -> None:
        stmt = update(UserAccount).where(UserAccount.id == user_id).values(last_login_at=datetime.now(UTC))
        await self.session.execute(stmt)


class DomainRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_by_org(self, org_id: UUID) -> list[str]:
        stmt = (
            select(OrgEmailDomain.domain)
            .where(OrgEmailDomain.org_id == org_id)
            .order_by(OrgEmailDomain.domain.asc())
        )
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def find_conflicts(self, org_id: UUID, domains: Sequence[str]) -> list[str]:
        if not domains:
            return []
        stmt = (
            select(OrgEmailDomain.domain)
            .where(OrgEmailDomain.domain.in_(list(domains)), OrgEmailDomain.org_id != org_id)
            .order_by(OrgEmailDomain.domain.asc())
        )
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def is_domain_allowed(self, org_id: UUID, domain: str) -> bool:
        stmt = select(OrgEmailDomain.id).where(
            OrgEmailDomain.org_id == org_id, OrgEmailDomain.domain == domain
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none() is not None

    async def replace_for_org(self, org_id: UUID, domains: Sequence[str]) -> list[str]:
        desired = sorted(dict.fromkeys(domains))
        existing = set(await self.list_by_org(org_id))
        desired_set = set(desired)

        to_delete = existing - desired_set
        if to_delete:
            await self.session.execute(
                delete(OrgEmailDomain).where(
                    OrgEmailDomain.org_id == org_id,
                    OrgEmailDomain.domain.in_(sorted(to_delete)),
                )
            )

        for domain in desired:
            if domain not in existing:
                self.session.add(OrgEmailDomain(org_id=org_id, domain=domain))

        await self.session.flush()
        return desired
