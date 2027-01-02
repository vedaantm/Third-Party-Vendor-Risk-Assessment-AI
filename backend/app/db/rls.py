# backend/app/db/rls.py
"""
The app's database role must be held to row-level security (ADR 0012)
====================================================================

Migration 0005 turns row-level security on for every tenant table. That
guards nothing if the app connects as a role Postgres lets past it: a
superuser, a BYPASSRLS role, a table owner (who can switch it off), or the
system role the cross-org functions run as. At startup, before serving
requests, main_api calls check_app_role() and refuses to start in any of
those cases, or if a tenant table has row-level security off.

The app connects as vendoriq_app (DATABASE_URL); migrations run as the
table owner (MIGRATION_DATABASE_URL). On SQLite (tests) nothing is checked.
"""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.database import Base

SYSTEM_ROLE = "vendoriq_system"


class UnsafeDatabaseRoleError(RuntimeError):
    """The app's database role would skip row-level security."""


def tenant_tables() -> list[str]:
    """Every table with an org_id column: each must be under row-level security."""
    import app.db.models  # noqa: F401  registers the tables

    return sorted(t.name for t in Base.metadata.tables.values() if "org_id" in t.c)


_ROLE = text(
    """
    SELECT current_user, r.rolsuper, r.rolbypassrls,
           pg_has_role(current_user, :system_role, 'MEMBER')
    FROM pg_roles r WHERE r.rolname = current_user
    """
)
_TABLES = text(
    """
    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
           pg_has_role(current_user, c.relowner, 'MEMBER')
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p')
      AND c.relname = ANY(:tables)
    """
)
# Row-level security is checked on the table a query names: a partition
# of a tenant table (audit_events by month, ADR 0051) read directly would
# skip it, so the app must have no access to any partition
_OPEN_PARTITIONS = text(
    """
    SELECT c.relname FROM pg_inherits i
    JOIN pg_class c ON c.oid = i.inhrelid
    JOIN pg_class p ON p.oid = i.inhparent
    JOIN pg_namespace n ON n.oid = p.relnamespace
    WHERE n.nspname = current_schema() AND p.relname = ANY(:tables)
      AND (has_table_privilege(current_user, c.oid, 'SELECT')
           OR has_table_privilege(current_user, c.oid, 'INSERT')
           OR has_table_privilege(current_user, c.oid, 'UPDATE')
           OR has_table_privilege(current_user, c.oid, 'DELETE'))
    ORDER BY c.relname
    """
)


async def problems(engine: AsyncEngine) -> list[str]:
    """Why this connection's role isn't held to row-level security; [] if it is."""
    if engine.dialect.name != "postgresql":
        return []
    tables = tenant_tables()
    async with engine.connect() as conn:
        has_system = (
            await conn.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": SYSTEM_ROLE}
            )
        ).first() is not None
        if not has_system:
            return [f"role {SYSTEM_ROLE} doesn't exist: run the migrations (0005)"]
        user, superuser, bypass, system = (
            await conn.execute(_ROLE, {"system_role": SYSTEM_ROLE})
        ).one()
        found = (await conn.execute(_TABLES, {"tables": tables})).all()
        open_partitions = (
            (await conn.execute(_OPEN_PARTITIONS, {"tables": tables})).scalars().all()
        )

    found_problems = []
    if superuser:
        found_problems.append(f"{user} is a superuser")
    if bypass:
        found_problems.append(f"{user} has BYPASSRLS")
    if system:
        found_problems.append(f"{user} can act as {SYSTEM_ROLE}")
    seen = set()
    for name, enabled, forced, owner in found:
        seen.add(name)
        if owner:
            found_problems.append(f"{user} owns {name}")
        if not (enabled and forced):
            found_problems.append(f"{name} has row-level security off")
    for name in sorted(set(tables) - seen):
        found_problems.append(f"table {name} is missing: run the migrations")
    for name in open_partitions:
        found_problems.append(f"{user} can use partition {name} directly")
    return found_problems


async def check_app_role(engine: AsyncEngine) -> None:
    """Raise UnsafeDatabaseRoleError unless the role is held to row-level security."""
    found = await problems(engine)
    if found:
        raise UnsafeDatabaseRoleError(
            "Refusing to start: the database role in DATABASE_URL would skip "
            "row-level security (" + "; ".join(found) + "). Connect as "
            "vendoriq_app and run migrations with MIGRATION_DATABASE_URL "
            "(docs/adr/0012-row-level-security.md)."
        )


# ─── The app role's login ─────────────────────────────────────────────────────

APP_ROLE = "vendoriq_app"


def app_role_of(url: str) -> str:
    """
    The database role a URL signs in as. Supabase's pooler adds the project
    to the user name (vendoriq_app.<project>); the role is the part before.
    """
    from sqlalchemy.engine import make_url

    return (make_url(url).username or "").split(".", 1)[0]


async def grant_app_login(
    owner_url: str, app_url: str, *, ssl: str | None = None
) -> None:
    """
    Let vendoriq_app sign in, with the password in app_url. Migration 0005
    creates the role NOLOGIN, because a password doesn't belong in a
    migration; this runs as the owner (MIGRATION_DATABASE_URL) after it.
    Re-running it sets the same password again.
    """
    from sqlalchemy.engine import make_url

    from app.db.database import build_engine

    role, password = app_role_of(app_url), make_url(app_url).password
    if role != APP_ROLE:
        raise ValueError(f"DATABASE_URL must sign in as {APP_ROLE}, not {role!r}")
    if not password:
        raise ValueError("DATABASE_URL has no password for vendoriq_app")
    # hide_parameters: a failure must not print the password in its message
    engine = build_engine(owner_url, pooled=False, ssl=ssl, hide_parameters=True)
    try:
        async with engine.begin() as conn:
            # Quoted by Postgres itself (format %I / %L): ALTER ROLE takes no
            # bind parameters
            statement = (
                await conn.execute(
                    text(
                        "SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', "
                        "CAST(:r AS text), CAST(:p AS text))"
                    ),
                    {"r": role, "p": password},
                )
            ).scalar_one()
            try:
                await conn.exec_driver_sql(statement)
            except DBAPIError as e:
                # The statement holds the password; report only Postgres's reason
                reason = str(getattr(e.orig, "args", ["?"])[0]).splitlines()[0]
                raise RuntimeError(f"could not let {role} sign in: {reason}") from None
    finally:
        await engine.dispose()
