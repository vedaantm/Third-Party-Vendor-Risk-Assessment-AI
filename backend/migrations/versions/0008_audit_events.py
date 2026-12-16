"""Tamper-evident audit log (Phase 1 item 11, ADR 0016)

- audit_events: each org's events, in a hash chain (seq 1, 2, 3…,
  hash = sha256(prev_hash + payload), app/services/audit.py).

On Postgres, audit_events is a tenant table (row-level security, forced,
the tenant_isolation policy), and append-only for the app: vendoriq_app
may SELECT and INSERT, never UPDATE or DELETE. Editing the log needs the
database owner, and even then the chain shows it: the nightly check
(scripts/verify_audit_chain.py) recomputes every hash.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-16

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
SYSTEM_ROLE = "vendoriq_system"
FUNCTIONS = ("vendoriq_audit_orgs()",)
TENANT_TABLES = ("audit_events",)
ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("org_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=True),
        sa.Column("target_id", sa.String(255), nullable=True),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("org_id", "seq", name="uq_audit_events_org_id_seq"),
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

    # The nightly check needs to know which orgs have a chain. The system
    # role may read the org_id column only, through this one function;
    # each chain is then read inside its own org, like any request.
    op.execute(f"GRANT SELECT (org_id) ON audit_events TO {SYSTEM_ROLE}")
    op.execute(
        f"CREATE POLICY system_audit_orgs ON audit_events "
        f"FOR SELECT TO {SYSTEM_ROLE} USING (true)"
    )
    op.execute(
        """
        CREATE FUNCTION vendoriq_audit_orgs()
        RETURNS TABLE (org_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT DISTINCT e.org_id FROM public.audit_events e
        $$
        """
    )
    for fn in FUNCTIONS:
        op.execute(f"ALTER FUNCTION {fn} OWNER TO {SYSTEM_ROLE}")
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO {APP_ROLE}")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for fn in FUNCTIONS:
            op.execute(f"DROP FUNCTION IF EXISTS {fn}")
    # Dropping the table drops its policy and grants
    op.drop_table("audit_events")
