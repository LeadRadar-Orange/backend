"""Create core.registration_request table and revoke direct tenant role access.

Revision ID: 2026_10_01_registration_request
Revises: 2026_09_30_org_email_domains
Create Date: 2026-10-01 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2026_10_01_registration_request"
down_revision: str | None = "2026_09_30_org_email_domains"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "registration_request",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_name", sa.String(length=255), nullable=False),
        sa.Column("country", sa.String(length=100), nullable=False),
        sa.Column("contact_name", sa.String(length=255), nullable=False),
        sa.Column("work_email", sa.String(length=255), nullable=False),
        sa.Column("phone", sa.String(length=64), nullable=False),
        sa.Column("note", sa.Text(), server_default="", nullable=False),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("approved_org_id", sa.UUID(), nullable=True),
        sa.Column("approved_user_id", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_registration_request_status"),
        sa.PrimaryKeyConstraint("id"),
        schema="core",
    )
    op.create_index(
        "ix_core_registration_request_status",
        "registration_request",
        ["status"],
        unique=False,
        schema="core",
    )
    op.create_index(
        "ix_core_registration_request_work_email",
        "registration_request",
        ["work_email"],
        unique=False,
        schema="core",
    )
    op.execute("REVOKE ALL ON TABLE core.registration_request FROM leadradar_app;")


def downgrade() -> None:
    op.drop_index("ix_core_registration_request_work_email", table_name="registration_request", schema="core")
    op.drop_index("ix_core_registration_request_status", table_name="registration_request", schema="core")
    op.drop_table("registration_request", schema="core")
