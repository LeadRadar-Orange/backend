from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from leadradar_auth.dependencies import get_current_principal
from leadradar_auth.schemas import Principal
from leadradar_core.settings import settings
from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, SessionTransaction

RLS_ROLE = "leadradar_app"
RLS_ORG_SETTING = "app.current_org_id"
TENANT_TABLES: tuple[str, ...] = (
    "company",
    "service",
    "signal_question",
    "icp_profile",
    "disqualification_rule",
    "scoring_profile",
    "config_revision",
    "document",
    "document_chunk",
    "extraction_state",
    "signal",
    "rejected_evidence",
    "lead_score",
    "analysis_run",
    "run_event",
    "feedback",
    "domain_event",
    "alert_rule",
    "notification",
    "outreach_job",
    "llm_call",
    "llm_cache",
)

_RLS_ENFORCE_KEY = "rls_enforce"
_RLS_ORG_KEY = "rls_org_id"

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
)

async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


@event.listens_for(Session, "after_begin")
def _apply_rls_on_begin(
    session: Session,
    transaction: SessionTransaction,
    connection: Connection,
) -> None:
    if getattr(transaction, "nested", False) or not session.info.get(_RLS_ENFORCE_KEY):
        return
    org_id: UUID | None = session.info.get(_RLS_ORG_KEY)
    connection.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))
    connection.execute(
        text("SELECT set_config(:setting, :org_id, true)"),
        {"setting": RLS_ORG_SETTING, "org_id": str(org_id) if org_id is not None else ""},
    )


def bind_tenant_session(session: AsyncSession, org_id: UUID | None) -> None:
    """Bind an AsyncSession so every transaction enforces Postgres RLS for `org_id`."""
    session.info[_RLS_ENFORCE_KEY] = True
    session.info[_RLS_ORG_KEY] = org_id


@asynccontextmanager
async def tenant_session(
    org_id: UUID | None,
    session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
) -> AsyncIterator[AsyncSession]:
    """Open an AsyncSession scoped to `org_id` via transaction-local Postgres role & GUC."""
    async with session_factory() as session:
        bind_tenant_session(session, org_id)
        yield session


async def get_unscoped_db_session() -> AsyncIterator[AsyncSession]:
    """Database session without tenant binding, for pre-auth login and user lookup."""
    async with async_session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_db_session(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> AsyncIterator[AsyncSession]:
    """Request database session bound to the caller's organization for Postgres RLS."""
    async with tenant_session(principal.org_id) as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
