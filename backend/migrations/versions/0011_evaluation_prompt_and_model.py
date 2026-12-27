"""What produced an evaluation's scores (ADR 0029)

- evaluations.prompt_hash: the sha256 of every prompt version the agents
  are built from (pipeline.PROMPT_HASH).
- evaluations.model_id: the models the agents ran on, sorted and
  comma-separated.

Both are nullable and not backfilled: evaluations from before this
migration were not recorded with them, and a guess would be wrong
evidence. The columns are covered by the table's existing grants and
row-level security policy, like every other column of evaluations.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "evaluations", sa.Column("prompt_hash", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "evaluations", sa.Column("model_id", sa.String(length=255), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("evaluations", "model_id")
    op.drop_column("evaluations", "prompt_hash")
