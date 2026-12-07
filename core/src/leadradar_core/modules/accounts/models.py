from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from leadradar_core.db.base import Base, CoreTableMixin
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column


class Org(Base, CoreTableMixin):
    __tablename__ = "org"
    __table_args__ = (
        CheckConstraint("org_id = id", name="ck_org_self_org_id"),
        CheckConstraint("length(btrim(name)) > 0", name="ck_org_name_nonempty"),
        {"schema": "core"},
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)

    def __init__(self, **kwargs: Any) -> None:
        oid = kwargs.get("id") or kwargs.get("org_id") or uuid4()
        kwargs.setdefault("id", oid)
        kwargs.setdefault("org_id", oid)
        super().__init__(**kwargs)


class Company(Base, CoreTableMixin):
    __tablename__ = "company"
    __table_args__ = (
        UniqueConstraint("org_id", "domain", name="uq_company_org_domain"),
        Index("idx_company_org_tracked", "org_id", "is_tracked"),
        {"schema": "core"},
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    domain: Mapped[str] = mapped_column(String(255), nullable=False)  # normalized lowercase
    aliases: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    own_domains: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    country_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    industry_ids: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    employees: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revenue_eur: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    hq_city: Mapped[str | None] = mapped_column(String(255), nullable=True)
    wikidata_qid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lei: Mapped[str | None] = mapped_column(String(64), nullable=True)
    crunchbase_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    homepage_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    careers_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    newsroom_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    ats: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    linkedin_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # public company addresses (info@, sales@ …): manual ones first, then what the resolver found
    emails: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    # public company numbers, same order: manual ones first, then what the resolver found on the website
    phones: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    ceo: Mapped[str | None] = mapped_column(String(255), nullable=True)  # current CEO (Wikidata P169)
    # website icon found by the resolver, else the Wikidata logo (P154); refreshed on every resolve
    logo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    origin: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)  # csv/manual/discovery
    is_tracked: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_analyzed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    hubspot_company_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    hubspot_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
