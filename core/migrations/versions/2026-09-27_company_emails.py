"""company.emails: public company addresses found on the website (imprint / contact page) or entered manually

Revision ID: 2026_09_27_company_emails
Revises: 2026_09_27_alert_digest
Create Date: 2026-09-27 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "2026_09_27_company_emails"
down_revision: str | None = "2026_09_27_alert_digest"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "company",
        sa.Column("emails", ARRAY(sa.String()), nullable=False, server_default="{}"),
        schema="core",
    )


def downgrade() -> None:
    op.drop_column("company", "emails", schema="core")
