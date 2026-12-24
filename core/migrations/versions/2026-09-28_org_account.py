"""Add organization constraints, seeded default organization row, and user org_id index.

Revision ID: 2026_09_28_org_account
Revises: 2026_09_27_config_revision
Create Date: 2026-09-28 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "2026_09_28_org_account"
down_revision: str | None = "2026_09_27_config_revision"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE core.org SET org_id = id WHERE org_id <> id;")
    op.execute(
        """
        INSERT INTO core.org (id, org_id, name)
        VALUES (
            '00000000-0000-0000-0000-000000000001',
            '00000000-0000-0000-0000-000000000001',
            'LeadRadar Main Org'
        )
        ON CONFLICT (id) DO NOTHING;
        """
    )
    op.create_check_constraint("ck_org_self_org_id", "org", "org_id = id", schema="core")
    op.create_check_constraint("ck_org_name_nonempty", "org", "length(btrim(name)) > 0", schema="core")
    op.create_index("ix_auth_user_account_org_id", "user_account", ["org_id"], unique=False, schema="auth")


def downgrade() -> None:
    op.drop_index("ix_auth_user_account_org_id", table_name="user_account", schema="auth")
    op.drop_constraint("ck_org_name_nonempty", "org", schema="core", type_="check")
    op.drop_constraint("ck_org_self_org_id", "org", schema="core", type_="check")
