"""API keys for integrations (Phase 1 item 10, ADR 0015)

- api_keys: one key per row, scoped to one org and a set of permissions.
  Only a SHA-256 of the key is stored.

On Postgres, api_keys is a tenant table (row-level security, forced, the
tenant_isolation policy). The app may read, add and update keys (revoke,
last-used time), never delete them: a revoked key stays on record.

A request with a key arrives before its org is known, so the lookup can't
go through the tenant policy. vendoriq_use_api_key(hash), a SECURITY
DEFINER function owned by vendoriq_system (like the invite lookup,
migration 0005), matches on the hash alone, records the use, and returns
only the key's id, org and permissions, and only for a key not revoked.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-16

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
SYSTEM_ROLE = "vendoriq_system"
TENANT_TABLES = ("api_keys",)
ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"
FUNCTIONS = ("vendoriq_use_api_key(text)",)


def upgrade() -> None:
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("org_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(255), nullable=True),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )
    op.create_index(
        "ix_api_keys_org_id_created_at", "api_keys", ["org_id", "created_at"]
    )

    if op.get_bind().dialect.name != "postgresql":
        return

    for table in TENANT_TABLES:
        # No DELETE: a revoked key stays on record
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {APP_ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} TO {APP_ROLE} "
            f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
        )

    # The system role: read keys, and set last_used_at, nothing else
    op.execute(f"GRANT SELECT, UPDATE (last_used_at) ON api_keys TO {SYSTEM_ROLE}")
    op.execute(
        f"CREATE POLICY system_key_lookup ON api_keys "
        f"FOR SELECT TO {SYSTEM_ROLE} USING (true)"
    )
    op.execute(
        f"CREATE POLICY system_key_use ON api_keys "
        f"FOR UPDATE TO {SYSTEM_ROLE} USING (revoked_at IS NULL)"
    )
    # last_used_at is written at most once a minute per key, so a busy
    # integration doesn't turn every request into a write
    op.execute(
        """
        CREATE FUNCTION vendoriq_use_api_key(lookup_hash text)
        RETURNS TABLE (id uuid, org_id uuid, permissions json)
        LANGUAGE sql VOLATILE SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            UPDATE public.api_keys k SET last_used_at = now()
            WHERE k.key_hash = lookup_hash AND k.revoked_at IS NULL
              AND (k.last_used_at IS NULL
                   OR k.last_used_at < now() - interval '1 minute');
            SELECT k.id, k.org_id, k.permissions FROM public.api_keys k
            WHERE k.key_hash = lookup_hash AND k.revoked_at IS NULL;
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
    # Dropping the table drops its policies and grants
    op.drop_index("ix_api_keys_org_id_created_at", table_name="api_keys")
    op.drop_table("api_keys")
