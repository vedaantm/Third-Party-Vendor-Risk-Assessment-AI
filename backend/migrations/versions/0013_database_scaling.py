"""Database scaling (Phase 4 item 11, ADR 0051)

- audit_events, on Postgres, partitioned by month of created_at
  (declarative range partitioning): audit_events_YYYY_MM tables, and
  audit_events_default for anything outside them. The existing events
  are copied in, unchanged, so every chain still verifies. A partitioned
  table can't have a constraint across its partitions, so the primary key
  becomes (id, created_at) and the unique (org_id, seq) goes;
- audit_chain_heads: each org's last event, moved in the same transaction
  as every append, only from seq n to n + 1. It replaces the unique
  (org_id, seq) on every database, so a chain still can't fork. Tenant-
  owned, under row-level security; the app may read, insert and update;
- vendoriq_audit_partition(month): makes one month's partition (moving in
  any of its rows the default partition caught). Only the owner may run
  it: scripts/audit_partitions.py does, at every start, twelve months on;
- (org_id, created_at) indexes on audit_events and evaluation_embeddings,
  the two tenant tables that lacked one (every list is by org, newest
  first);
- jobs.result_key and evaluations.agent_outputs_key: where the large JSON
  now goes, in object storage (app/services/blobs.py). The old columns
  stay, for the rows already in them.

Revision ID: 0013
Revises: 0012
Create Date: 2027-01-02

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
SYSTEM_ROLE = "vendoriq_system"
TENANT_TABLES = ("audit_chain_heads",)  # tests/test_rls.py reads this
ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"
MONTHS_AHEAD = 12

COLUMNS = (
    "id, org_id, seq, actor, action, target_type, target_id, details, "
    "created_at, prev_hash, hash"
)

PARTITION_FUNCTION = """
CREATE FUNCTION vendoriq_audit_partition(month timestamp)
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    lo   timestamptz := date_trunc('month', month) AT TIME ZONE 'UTC';
    hi   timestamptz := (date_trunc('month', month) + interval '1 month') AT TIME ZONE 'UTC';
    name text := 'audit_events_' || to_char(date_trunc('month', month), 'YYYY_MM');
BEGIN
    IF to_regclass('public.' || name) IS NOT NULL THEN
        RETURN;
    END IF;
    -- Built beside the table, filled with the rows of that month the
    -- default partition caught, then attached: the default can't keep
    -- rows that belong to a partition
    EXECUTE format(
        'CREATE TABLE public.%I (LIKE public.audit_events INCLUDING DEFAULTS)', name
    );
    EXECUTE format(
        'WITH moved AS (DELETE FROM public.audit_events_default '
        'WHERE created_at >= %L AND created_at < %L RETURNING *) '
        'INSERT INTO public.%I SELECT * FROM moved',
        lo, hi, name
    );
    EXECUTE format(
        'ALTER TABLE public.audit_events ATTACH PARTITION public.%I '
        'FOR VALUES FROM (%L) TO (%L)',
        name, lo, hi
    );
END
$$
"""

AUDIT_ORGS_FUNCTION = """
CREATE FUNCTION vendoriq_audit_orgs()
RETURNS TABLE (org_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
    SELECT DISTINCT e.org_id FROM public.audit_events e
$$
"""

HEADS_FROM_EVENTS = """
INSERT INTO audit_chain_heads (org_id, seq, hash)
SELECT e.org_id, e.seq, e.hash FROM {events} e
WHERE e.seq = (SELECT MAX(x.seq) FROM {events} x WHERE x.org_id = e.org_id)
"""


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _audit_policies() -> None:
    """Migration 0008's rules, on the (new) audit_events table."""
    op.execute(f"GRANT SELECT, INSERT ON audit_events TO {APP_ROLE}")
    op.execute("ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_events FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON audit_events TO {APP_ROLE} "
        f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
    )
    op.execute(f"GRANT SELECT (org_id) ON audit_events TO {SYSTEM_ROLE}")
    op.execute(
        f"CREATE POLICY system_audit_orgs ON audit_events FOR SELECT TO {SYSTEM_ROLE} USING (true)"
    )
    # Its body names the table, so it is made again for the new one
    op.execute("DROP FUNCTION IF EXISTS vendoriq_audit_orgs()")
    op.execute(AUDIT_ORGS_FUNCTION)
    op.execute(f"ALTER FUNCTION vendoriq_audit_orgs() OWNER TO {SYSTEM_ROLE}")
    op.execute("REVOKE ALL ON FUNCTION vendoriq_audit_orgs() FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION vendoriq_audit_orgs() TO {APP_ROLE}")


def _audit_indexes() -> None:
    op.create_index("ix_audit_events_org_id_seq", "audit_events", ["org_id", "seq"])
    op.create_index(
        "ix_audit_events_org_id_created_at", "audit_events", ["org_id", "created_at"]
    )


def upgrade() -> None:
    op.add_column("jobs", sa.Column("result_key", sa.String(255), nullable=True))
    op.add_column(
        "evaluations", sa.Column("agent_outputs_key", sa.String(255), nullable=True)
    )

    op.drop_index("ix_evaluation_embeddings_org_id", table_name="evaluation_embeddings")
    op.create_index(
        "ix_evaluation_embeddings_org_id_created_at",
        "evaluation_embeddings",
        ["org_id", "created_at"],
    )

    op.create_table(
        "audit_chain_heads",
        sa.Column("org_id", sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
    )

    if not _postgres():
        op.execute(HEADS_FROM_EVENTS.format(events="audit_events"))
        with op.batch_alter_table("audit_events") as batch:
            batch.drop_constraint("uq_audit_events_org_id_seq", type_="unique")
        _audit_indexes()
        return

    # ── audit_events, partitioned by month ─────────────────────────────
    op.execute("ALTER TABLE audit_events RENAME TO audit_events_unpartitioned")
    # The owner reads every org's rows to copy them (its FORCE applies to
    # the owner too); the table is dropped below
    op.execute("ALTER TABLE audit_events_unpartitioned NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "ALTER TABLE audit_events_unpartitioned "
        "RENAME CONSTRAINT audit_events_pkey TO audit_events_unpartitioned_pkey"
    )
    op.execute(
        "ALTER TABLE audit_events_unpartitioned DROP CONSTRAINT uq_audit_events_org_id_seq"
    )
    op.execute(
        """
        CREATE TABLE audit_events (
            id          uuid         NOT NULL,
            org_id      uuid         NOT NULL,
            seq         integer      NOT NULL,
            actor       varchar(255) NOT NULL,
            action      varchar(64)  NOT NULL,
            target_type varchar(64),
            target_id   varchar(255),
            details     json         NOT NULL,
            created_at  timestamptz  NOT NULL,
            prev_hash   varchar(64)  NOT NULL,
            hash        varchar(64)  NOT NULL,
            CONSTRAINT audit_events_pkey PRIMARY KEY (id, created_at)
        ) PARTITION BY RANGE (created_at)
        """
    )
    op.execute("CREATE TABLE audit_events_default PARTITION OF audit_events DEFAULT")
    _audit_indexes()
    op.execute(PARTITION_FUNCTION)
    op.execute("REVOKE ALL ON FUNCTION vendoriq_audit_partition(timestamp) FROM PUBLIC")
    # A partition for every month with events, and the year ahead
    op.execute(
        f"""
        SELECT vendoriq_audit_partition(m) FROM generate_series(
            date_trunc('month', COALESCE(
                (SELECT min(created_at) FROM audit_events_unpartitioned), now()
            ) AT TIME ZONE 'UTC'),
            date_trunc('month', now() AT TIME ZONE 'UTC') + interval '{MONTHS_AHEAD} months',
            interval '1 month'
        ) AS m
        """
    )
    op.execute(
        f"INSERT INTO audit_events ({COLUMNS}) "
        f"SELECT {COLUMNS} FROM audit_events_unpartitioned"
    )
    op.execute(HEADS_FROM_EVENTS.format(events="audit_events_unpartitioned"))
    op.execute("DROP TABLE audit_events_unpartitioned")
    _audit_policies()

    # ── audit_chain_heads: tenant-owned, no DELETE ─────────────────────
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON audit_chain_heads TO {APP_ROLE}")
    op.execute("ALTER TABLE audit_chain_heads ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_chain_heads FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON audit_chain_heads TO {APP_ROLE} "
        f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
    )


def downgrade() -> None:
    if _postgres():
        op.execute(
            """
            CREATE TABLE audit_events_flat (
                id          uuid         NOT NULL PRIMARY KEY,
                org_id      uuid         NOT NULL,
                seq         integer      NOT NULL,
                actor       varchar(255) NOT NULL,
                action      varchar(64)  NOT NULL,
                target_type varchar(64),
                target_id   varchar(255),
                details     json         NOT NULL,
                created_at  timestamptz  NOT NULL,
                prev_hash   varchar(64)  NOT NULL,
                hash        varchar(64)  NOT NULL,
                CONSTRAINT uq_audit_events_org_id_seq UNIQUE (org_id, seq)
            )
            """
        )
        op.execute("ALTER TABLE audit_events NO FORCE ROW LEVEL SECURITY")
        op.execute(
            f"INSERT INTO audit_events_flat ({COLUMNS}) SELECT {COLUMNS} FROM audit_events"
        )
        # Drops every partition, its policies and grants
        op.execute("DROP TABLE audit_events")
        op.execute("DROP FUNCTION IF EXISTS vendoriq_audit_partition(timestamp)")
        op.execute("ALTER TABLE audit_events_flat RENAME TO audit_events")
        op.execute(
            "ALTER TABLE audit_events RENAME CONSTRAINT audit_events_flat_pkey TO audit_events_pkey"
        )
        _audit_policies()
    else:
        op.drop_index("ix_audit_events_org_id_created_at", table_name="audit_events")
        op.drop_index("ix_audit_events_org_id_seq", table_name="audit_events")
        with op.batch_alter_table("audit_events") as batch:
            batch.create_unique_constraint(
                "uq_audit_events_org_id_seq", ["org_id", "seq"]
            )

    op.drop_table("audit_chain_heads")
    op.drop_index(
        "ix_evaluation_embeddings_org_id_created_at", table_name="evaluation_embeddings"
    )
    op.create_index(
        "ix_evaluation_embeddings_org_id", "evaluation_embeddings", ["org_id"]
    )
    op.drop_column("evaluations", "agent_outputs_key")
    op.drop_column("jobs", "result_key")
