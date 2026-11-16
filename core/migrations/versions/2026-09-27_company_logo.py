"""company.logo_url: the website icon found by the resolver, else the Wikidata logo

Revision ID: 2026_09_27_company_logo
Revises: 2026_09_27_company_contacts
Create Date: 2026-09-27 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2026_09_27_company_logo"
down_revision: str | None = "2026_09_27_company_contacts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("company", sa.Column("logo_url", sa.Text(), nullable=True), schema="core")


def downgrade() -> None:
    op.drop_column("company", "logo_url", schema="core")
