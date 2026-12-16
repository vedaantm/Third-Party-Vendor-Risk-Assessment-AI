"""Decisions, and who ran each evaluation (Phase 1 item 9, ADR 0014)

- evaluations.run_by, jobs.run_by: the user who started it (token sub).
  Rows from before stay NULL; an evaluation with no recorded runner can't
  be decided on, because separation of duties can't be checked for it.
- decisions: one approver's approve / reject on one evaluation.

On Postgres, decisions is a tenant table like the others (migration 0005,
ADR 0012): row-level security, forced, the tenant_isolation policy. And it
is append-only for the app: vendoriq_app may SELECT and INSERT, never
UPDATE or DELETE, so a recorded decision can't be changed or removed by
the app. Evaluations can't be deleted while they have decisions
(ON DELETE RESTRICT).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-15

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
# Tables with org_id added at this revision; with 0005's, every tenant table
TENANT_TABLES = ("decisions",)
ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    for table in ("evaluations", "jobs"):
        op.add_column(table, sa.Column("run_by", sa.String(255), nullable=True))

    op.create_table(
        "decisions",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("org_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column(
            "evaluation_id",
            sa.String(255),
            sa.ForeignKey("evaluations.evaluation_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("decided_by", sa.String(255), nullable=False),
        sa.Column("decided_by_name", sa.String(255), nullable=True),
        sa.Column("decision", sa.String(10), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("ai_recommendation", sa.String(50), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "decision IN ('approve', 'reject')", name="ck_decisions_decision"
        ),
        sa.UniqueConstraint(
            "evaluation_id", "decided_by", name="uq_decisions_evaluation_decided_by"
        ),
    )
    op.create_index(
        "ix_decisions_org_id_created_at",
        "decisions",
        ["org_id", "created_at"],
        unique=False,
    )

    if op.get_bind().dialect.name != "postgresql":
        return
    for table in TENANT_TABLES:
        # Append-only for the app: no UPDATE, no DELETE
        op.execute(f"GRANT SELECT, INSERT ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} TO {APP_ROLE} "
            f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
        )


def downgrade() -> None:
    # Dropping the table drops its policy and grants
    op.drop_index("ix_decisions_org_id_created_at", table_name="decisions")
    op.drop_table("decisions")
    for table in ("jobs", "evaluations"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("run_by")
