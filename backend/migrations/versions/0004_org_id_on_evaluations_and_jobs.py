"""evaluations, jobs: org_id NOT NULL (Phase 1 item 5)

Evaluations and jobs were readable by every signed-in user. Both tables
now carry the org that created the row, taken from the caller's verified
token, and an index on (org_id, created_at) for the per-org lists.

Existing rows predate tenancy: they are backfilled with DEFAULT_ORG_ID
(app.settings), its one remaining use. They stay invisible to every org
until a real org takes that id or the rows are reassigned by hand (ADR 0009).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-13

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("evaluations", "jobs")


def _backfill_org_id() -> str:
    from app.settings import settings

    return str(settings.default_org_id)


def upgrade() -> None:
    org = _backfill_org_id()
    for name in TABLES:
        # nullable first so existing rows can be filled, then NOT NULL
        op.add_column(name, sa.Column("org_id", sa.Uuid(as_uuid=False), nullable=True))
        table = sa.table(name, sa.column("org_id", sa.Uuid(as_uuid=False)))
        op.execute(table.update().where(table.c.org_id.is_(None)).values(org_id=org))
        # batch: SQLite can't change nullability in place (env.py turns batch on there)
        with op.batch_alter_table(name) as batch:
            batch.alter_column(
                "org_id", existing_type=sa.Uuid(as_uuid=False), nullable=False
            )
        op.create_index(
            f"ix_{name}_org_id_created_at", name, ["org_id", "created_at"], unique=False
        )


def downgrade() -> None:
    for name in reversed(TABLES):
        op.drop_index(f"ix_{name}_org_id_created_at", table_name=name)
        with op.batch_alter_table(name) as batch:
            batch.drop_column("org_id")
