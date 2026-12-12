from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from leadradar_auth.domains import (
    DomainConflictError,
    EmailDomainNotAllowedError,
    extract_email_domain,
    normalize_domains,
)
from leadradar_auth.models import UserAccount
from leadradar_auth.repository import DomainRepository, UserRepository
from leadradar_auth.schemas import Principal, UserCreate, UserUpdate
from leadradar_auth.security import DUMMY_HASH, hash_password, verify_password
from leadradar_auth.settings import auth_settings


class AuthService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = UserRepository(session)
        self.domains = DomainRepository(session)

    async def authenticate(self, email: str, password: str) -> tuple[UserAccount, Principal] | None:
        normalized_email = email.strip().lower()
        user = await self.repo.get_by_email(normalized_email)

        if user is None:
            # Prevent timing attacks by computing dummy verification
            verify_password(password, DUMMY_HASH)
            return None

        if not user.is_active:
            return None

        if not verify_password(password, user.password_hash):
            return None

        await self.repo.update_last_login(user.id)
        await self.session.commit()

        principal = Principal(
            user_id=user.id,
            org_id=user.org_id,
            email=user.email,
            role=user.role,  # type: ignore
            full_name=user.full_name,
        )
        return user, principal

    async def authenticate_verified_email(self, email: str) -> tuple[UserAccount, Principal] | None:
        """Sign in an active user via external identity (e.g. Google) only if their email domain is allowed."""
        normalized_email = email.strip().lower()
        user = await self.repo.get_by_email(normalized_email)
        if user is None or not user.is_active:
            return None
        if not await self.is_email_allowed(user.org_id, user.email):
            return None

        await self.repo.update_last_login(user.id)
        await self.session.commit()

        principal = Principal(
            user_id=user.id,
            org_id=user.org_id,
            email=user.email,
            role=user.role,  # type: ignore
            full_name=user.full_name,
        )
        return user, principal

    async def list_domains(self, org_id: UUID) -> list[str]:
        return await self.domains.list_by_org(org_id)

    async def replace_domains(
        self,
        org_id: UUID,
        raw_domains: Sequence[str],
        *,
        commit: bool = True,
    ) -> list[str]:
        normalized = normalize_domains(raw_domains)
        conflicts = await self.domains.find_conflicts(org_id, normalized)
        if conflicts:
            raise DomainConflictError(
                f"Domain already belongs to another organization: {', '.join(conflicts)}"
            )
        try:
            updated = await self.domains.replace_for_org(org_id, normalized)
            if commit:
                await self.session.commit()
        except IntegrityError as exc:
            if commit:
                await self.session.rollback()
            raise DomainConflictError("Domain already belongs to another organization") from exc
        return updated

    async def is_email_allowed(self, org_id: UUID, email: str) -> bool:
        domain = extract_email_domain(email)
        return await self.domains.is_domain_allowed(org_id, domain)

    async def create_user(
        self,
        user_in: UserCreate,
        *,
        check_domain: bool = True,
        commit: bool = True,
    ) -> UserAccount:
        normalized_email = user_in.email.strip().lower()
        target_org_id = user_in.org_id or auth_settings.DEFAULT_ORG_ID
        if check_domain and not await self.is_email_allowed(target_org_id, normalized_email):
            domain = extract_email_domain(normalized_email)
            raise EmailDomainNotAllowedError(f"Email domain '{domain}' is not allowed for this organization")

        existing = await self.repo.get_by_email(normalized_email)
        if existing:
            raise ValueError(f"User with email '{normalized_email}' already exists")

        user = UserAccount(
            org_id=target_org_id,
            email=normalized_email,
            password_hash=hash_password(user_in.password),
            full_name=user_in.full_name,
            role=user_in.role,
            is_active=True,
        )
        created = await self.repo.create(user)
        if commit:
            await self.session.commit()
        return created

    async def get_by_id(self, user_id: UUID, *, org_id: UUID | None = None) -> UserAccount | None:
        return await self.repo.get_by_id(user_id, org_id=org_id)

    async def list_users(self, org_id: UUID) -> list[UserAccount]:
        return await self.repo.list_by_org(org_id)

    async def update_user(
        self,
        user_id: UUID,
        user_update: UserUpdate,
        *,
        org_id: UUID | None = None,
    ) -> UserAccount | None:
        user = await self.repo.get_by_id(user_id, org_id=org_id)
        if not user:
            return None

        if user_update.full_name is not None:
            user.full_name = user_update.full_name
        if user_update.role is not None:
            user.role = user_update.role
        if user_update.is_active is not None:
            user.is_active = user_update.is_active
        if user_update.password is not None:
            user.password_hash = hash_password(user_update.password)

        await self.session.commit()
        await self.session.refresh(user)
        return user
