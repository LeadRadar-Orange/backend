"""company.phones and company.ceo: public company numbers found on the website and the CEO from Wikidata

Revision ID: 2026_09_27_company_contacts
Revises: 2026_09_27_notif_details_hook
Create Date: 2026-09-27 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "2026_09_27_company_contacts"
down_revision: str | None = "2026_09_27_notif_details_hook"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "company",
        sa.Column("phones", ARRAY(sa.String()), nullable=False, server_default="{}"),
        schema="core",
    )
    op.add_column("company", sa.Column("ceo", sa.String(255), nullable=True), schema="core")


def downgrade() -> None:
    op.drop_column("company", "ceo", schema="core")
    op.drop_column("company", "phones", schema="core")
