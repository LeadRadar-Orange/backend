"""run_event(company_id, id): the latest event of a company (GET /companies last_run_*, GET /leads analysis_status)

Revision ID: 2026_09_27_run_event_company
Revises: 2026_09_27_company_emails
Create Date: 2026-09-27 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "2026_09_27_run_event_company"
down_revision: str | None = "2026_09_27_company_emails"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "idx_run_event_company_id",
        "run_event",
        ["company_id", "id"],
        schema="core",
        postgresql_where="company_id IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_index("idx_run_event_company_id", table_name="run_event", schema="core")
