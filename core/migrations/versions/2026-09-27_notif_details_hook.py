"""notification.details (snapshot of the event's signal / tier change); lead_score hook columns

Revision ID: 2026_09_27_notif_details_hook
Revises: 2026_09_27_run_event_company
Create Date: 2026-09-27 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "2026_09_27_notif_details_hook"
down_revision: str | None = "2026_09_27_run_event_company"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "notification",
        sa.Column("details", postgresql.JSONB(), server_default="{}", nullable=False),
        schema="core",
    )
    op.add_column("lead_score", sa.Column("hook", sa.Text(), nullable=True), schema="core")
    op.add_column(
        "lead_score",
        sa.Column("hook_signal_ids", postgresql.JSONB(), server_default="[]", nullable=False),
        schema="core",
    )
    op.add_column("lead_score", sa.Column("hook_input_hash", sa.String(64), nullable=True), schema="core")
    # current scores (hook_input_hash NULL) are picked up by the hooks task: existing leads get hooks too
    op.create_index(
        "idx_lead_score_hook_pending",
        "lead_score",
        ["computed_at"],
        schema="core",
        postgresql_where="is_current = true AND hook_input_hash IS NULL",
    )


def downgrade() -> None:
    op.drop_index("idx_lead_score_hook_pending", table_name="lead_score", schema="core")
    op.drop_column("lead_score", "hook_input_hash", schema="core")
    op.drop_column("lead_score", "hook_signal_ids", schema="core")
    op.drop_column("lead_score", "hook", schema="core")
    op.drop_column("notification", "details", schema="core")
