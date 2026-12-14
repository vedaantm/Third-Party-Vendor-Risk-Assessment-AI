"""Row-level security on every tenant table (Phase 1 item 4, ADR 0012)

Postgres itself now refuses another org's rows, behind the repository
filter (ADR 0011). Every tenant table gets:

    ENABLE + FORCE ROW LEVEL SECURITY
    POLICY tenant_isolation TO vendoriq_app
        USING / WITH CHECK  org_id = the transaction's app.org_id

With no org set, the policy matches nothing: reads return no rows and
writes are refused. NULLIF is needed because a custom setting that was once
set LOCAL reads back as '' (not NULL) for the rest of the connection, and
''::uuid is an error, not "no rows".

Two roles, both NOLOGIN here (a password doesn't belong in a migration;
scripts/app_db_login.py grants the login):

    vendoriq_app     the app connects as this. Table privileges only: it
                     owns nothing, isn't a superuser and can't bypass RLS.
    vendoriq_system  owns three SECURITY DEFINER functions, the only
                     cross-org paths, each with its own narrow policy:
                       vendoriq_engagement_for_invite(hash)  the portal
                       vendoriq_unfinished_documents()       startup recovery
                       vendoriq_fail_interrupted(ids, error) startup recovery
                     vendoriq_app may call them but is not a member, so it
                     can't SET ROLE to it.

Roles belong to the whole cluster, not one database, so they are created
only if missing and the downgrade leaves them (other databases on the
server may use them). On SQLite this migration does nothing.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-14

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
SYSTEM_ROLE = "vendoriq_system"

# Every table with org_id at this revision. A test fails if a model gains
# org_id without a later migration putting its table under RLS.
TENANT_TABLES = (
    "evaluations",
    "jobs",
    "vendor_engagements",
    "vendor_documents",
    "questionnaire_answers",
)
# Shared public data (ADR 0010): readable and writable by every org
SHARED_TABLES = ("cert_cache",)

ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"

FUNCTIONS = (
    "vendoriq_engagement_for_invite(text)",
    "vendoriq_unfinished_documents()",
    "vendoriq_fail_interrupted(uuid[], text)",
)


def _create_role(name: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{name}') THEN
                CREATE ROLE {name} NOLOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT;
            END IF;
        END
        $$
        """
    )


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    _create_role(APP_ROLE)
    _create_role(SYSTEM_ROLE)
    # Needed to hand the functions to the system role (ALTER ... OWNER TO
    # requires membership; a superuser has it anyway)
    op.execute(f"GRANT {SYSTEM_ROLE} TO CURRENT_USER")

    op.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}, {SYSTEM_ROLE}")
    for table in TENANT_TABLES + SHARED_TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {APP_ROLE}")

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        # FORCE: the owner is held to the policies too. Only superusers and
        # BYPASSRLS roles skip them, and the app's startup check refuses those.
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} TO {APP_ROLE} "
            f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
        )

    # ── The cross-org paths ───────────────────────────────
    # The system role sees only what its functions need: engagements to
    # read (the invite lookup), documents to read and fail (recovery).
    op.execute(f"GRANT SELECT ON vendor_engagements TO {SYSTEM_ROLE}")
    op.execute(f"GRANT SELECT, UPDATE ON vendor_documents TO {SYSTEM_ROLE}")
    op.execute(
        f"CREATE POLICY system_invite_lookup ON vendor_engagements "
        f"FOR SELECT TO {SYSTEM_ROLE} USING (true)"
    )
    op.execute(
        f"CREATE POLICY system_read_documents ON vendor_documents "
        f"FOR SELECT TO {SYSTEM_ROLE} USING (true)"
    )
    op.execute(
        f"CREATE POLICY system_fail_documents ON vendor_documents "
        f"FOR UPDATE TO {SYSTEM_ROLE} "
        f"USING (parse_status = 'parsing') WITH CHECK (parse_status = 'failed')"
    )

    # search_path is pinned so a caller can't shadow a table with its own
    op.execute(
        """
        CREATE FUNCTION vendoriq_engagement_for_invite(token_hash text)
        RETURNS SETOF vendor_engagements
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT * FROM public.vendor_engagements
            WHERE invite_token_hash = token_hash
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION vendoriq_unfinished_documents()
        RETURNS TABLE (id uuid, org_id uuid, parse_status varchar)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT d.id, d.org_id, d.parse_status FROM public.vendor_documents d
            WHERE d.parse_status IN ('pending', 'parsing')
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION vendoriq_fail_interrupted(document_ids uuid[], error text)
        RETURNS void
        LANGUAGE sql VOLATILE SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            UPDATE public.vendor_documents
            SET parse_status = 'failed', parse_error = error, evidence_tier = NULL
            WHERE id = ANY(document_ids) AND parse_status = 'parsing'
        $$
        """
    )
    for fn in FUNCTIONS:
        op.execute(f"ALTER FUNCTION {fn} OWNER TO {SYSTEM_ROLE}")
        # Functions are executable by PUBLIC by default; only the app may
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO {APP_ROLE}")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    for fn in FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {fn}")
    op.execute("DROP POLICY IF EXISTS system_fail_documents ON vendor_documents")
    op.execute("DROP POLICY IF EXISTS system_read_documents ON vendor_documents")
    op.execute("DROP POLICY IF EXISTS system_invite_lookup ON vendor_engagements")
    for table in TENANT_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for table in TENANT_TABLES + SHARED_TABLES:
        op.execute(f"REVOKE ALL ON {table} FROM {APP_ROLE}, {SYSTEM_ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {APP_ROLE}, {SYSTEM_ROLE}")
    # The roles stay: they belong to the cluster, not this database.
