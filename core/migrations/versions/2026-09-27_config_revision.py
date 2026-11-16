"""config_revision: history of ICP and signal question changes (who, before / after, impact), revertable

Revision ID: 2026_09_27_config_revision
Revises: 2026_09_27_company_logo
Create Date: 2026-09-27 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "2026_09_27_config_revision"
down_revision: str | None = "2026_09_27_company_logo"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "config_revision",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column(
            "service_id", sa.Uuid(), sa.ForeignKey("core.service.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("entity", sa.String(32), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("before", JSONB(), nullable=True),
        sa.Column("after", JSONB(), nullable=True),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("user_name", sa.String(255), nullable=True),
        sa.Column("user_role", sa.String(16), nullable=True),
        sa.Column("impact", JSONB(), nullable=True),
        sa.Column("reverted_from", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        schema="core",
    )
    op.create_index(
        "idx_config_revision_service_created", "config_revision", ["service_id", "created_at"], schema="core"
    )


def downgrade() -> None:
    op.drop_index("idx_config_revision_service_created", table_name="config_revision", schema="core")
    op.drop_table("config_revision", schema="core")
