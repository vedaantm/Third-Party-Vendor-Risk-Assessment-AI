"""Which company an evaluation was about (ADR 0024)

- evaluations.vendor_identity: the VendorIdentity the evaluation ran on
  (company_id, kind, the identifiers it used). Nullable: evaluations from
  before the company directory have none.

The column is covered by the table's existing grants and row-level
security policy, like every other column of evaluations.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("evaluations", sa.Column("vendor_identity", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("evaluations", "vendor_identity")
