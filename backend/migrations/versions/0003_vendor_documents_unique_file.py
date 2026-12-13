"""vendor_documents: one row per file per engagement

The same file uploaded twice at once could pass the duplicate check in
both requests and be stored twice (review finding m2). A unique
constraint on (engagement_id, sha256) makes the database the referee: the
loser of the race gets an IntegrityError and returns the winner's row.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-13

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = "uq_vendor_documents_engagement_sha256"


def upgrade() -> None:
    # batch: SQLite can't add a constraint in place (env.py turns batch on there)
    with op.batch_alter_table("vendor_documents") as batch:
        batch.create_unique_constraint(CONSTRAINT, ["engagement_id", "sha256"])


def downgrade() -> None:
    with op.batch_alter_table("vendor_documents") as batch:
        batch.drop_constraint(CONSTRAINT, type_="unique")
