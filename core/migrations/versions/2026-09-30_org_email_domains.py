"""Add organization email domain allowlist table and seed leadradar.ai for the default org.

Revision ID: 2026_09_30_org_email_domains
Revises: 2026_09_29_postgres_rls
Create Date: 2026-09-30 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2026_09_30_org_email_domains"
down_revision: str | None = "2026_09_29_postgres_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "org_email_domain",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("domain = lower(btrim(domain))", name="ck_org_email_domain_normalized"),
        sa.CheckConstraint("length(domain) > 0", name="ck_org_email_domain_nonempty"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("domain", name="uq_org_email_domain_domain"),
        schema="auth",
    )
    op.create_index("ix_auth_org_email_domain_org_id", "org_email_domain", ["org_id"], unique=False, schema="auth")
    op.create_index("ix_auth_org_email_domain_domain", "org_email_domain", ["domain"], unique=True, schema="auth")
    op.execute(
        """
        INSERT INTO auth.org_email_domain (id, org_id, domain)
        VALUES (
            '00000000-0000-0000-0000-000000000001',
            '00000000-0000-0000-0000-000000000001',
            'leadradar.ai'
        )
        ON CONFLICT (domain) DO NOTHING;
        """
    )


def downgrade() -> None:
    op.drop_index("ix_auth_org_email_domain_domain", table_name="org_email_domain", schema="auth")
    op.drop_index("ix_auth_org_email_domain_org_id", table_name="org_email_domain", schema="auth")
    op.drop_table("org_email_domain", schema="auth")
