from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from leadradar_core.db.base import Base, CoreTableMixin
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Numeric, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column


class LeadScore(Base, CoreTableMixin):
    __tablename__ = "lead_score"
    __table_args__ = (
        Index(
            "idx_lead_score_service_priority_current",
            "org_id",
            "service_id",
            "priority",
            postgresql_where=text("is_current = true"),
        ),
        Index("idx_lead_score_company_service", "company_id", "service_id"),
        Index(
            "idx_lead_score_hook_pending",
            "computed_at",
            postgresql_where=text("is_current = true AND hook_input_hash IS NULL"),
        ),
        {"schema": "core"},
    )

    company_id: Mapped[UUID] = mapped_column(
        ForeignKey("core.company.id", ondelete="CASCADE"), nullable=False
    )
    service_id: Mapped[UUID] = mapped_column(
        ForeignKey("core.service.id", ondelete="CASCADE"), nullable=False
    )
    scoring_profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("core.scoring_profile.id", ondelete="CASCADE"), nullable=False
    )
    fit: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    intent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    risk: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    priority: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)  # hot / warm / cold
    disqualified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    rule_hits: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    fit_details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    breakdown: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    why_now: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    data_gaps: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # hook: one or two AI sentences on why this company and why this score (worker.hooks), in English; null
    # until generated or when it failed the grounding check. hook_input_hash is set once the score was
    # processed (hook or not): an unchanged input reuses the previous row's hook without an AI call.
    hook: Mapped[str | None] = mapped_column(Text, nullable=True)
    hook_signal_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]", nullable=False
    )
    hook_input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
