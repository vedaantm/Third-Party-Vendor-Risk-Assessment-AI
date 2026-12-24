"""Company directory (ADR 0023)

- companies: listed companies worldwide from Wikidata and the SEC, with
  their names and aliases, tickers and exchanges, CIK, LEI, websites.

Public reference data, shared by every org and holding nothing of any
org's: no org_id, no row-level security. The app may only read it
(vendoriq_app: SELECT); the refresh command writes it as the owner.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-23

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
# Shared, read-only for the app (ADR 0023)
READ_ONLY_TABLES = ("companies",)


def upgrade() -> None:
    op.create_table(
        "companies",
        sa.Column("company_id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(512), nullable=False),
        sa.Column("names", sa.JSON(), nullable=False),
        sa.Column("country", sa.String(2), nullable=True),
        sa.Column("cik", sa.String(10), nullable=True),
        sa.Column("lei", sa.String(20), nullable=True),
        sa.Column("websites", sa.JSON(), nullable=False),
        sa.Column("listings", sa.JSON(), nullable=False),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_companies_cik", "companies", ["cik"], unique=False)
    op.create_index("ix_companies_lei", "companies", ["lei"], unique=False)

    if op.get_bind().dialect.name != "postgresql":
        return
    for table in READ_ONLY_TABLES:
        op.execute(f"GRANT SELECT ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    # Dropping the table drops its grants
    op.drop_index("ix_companies_lei", table_name="companies")
    op.drop_index("ix_companies_cik", table_name="companies")
    op.drop_table("companies")
