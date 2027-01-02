# backend/migrations/env.py

"""
Alembic environment for VendorIQ (async, same engine options as the app).

Database URL, in order:
  1. `alembic -x url=<url> ...`      — tests and one-off checks
  2. MIGRATION_DATABASE_URL          — the tables' owner (ADR 0012)
  3. DATABASE_URL                    — if no migration URL is set
     (2 and 3 via app.settings: environment, then backend/.env)

Run from backend/:  uv run alembic upgrade head
"""

import asyncio
import re
from logging.config import fileConfig

from alembic import context
from sqlalchemy import text

import app.db.models  # noqa: F401 — registers every table on Base.metadata
from app.db.database import Base, build_engine

config = context.config

# Tests set skip_logging so Alembic doesn't reconfigure pytest's logging.
if config.config_file_name is not None and not config.attributes.get("skip_logging"):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
MIGRATION_LOCK = "vendoriq.migrations"


def _url() -> str:
    url = context.get_x_argument(as_dictionary=True).get("url")
    if url:
        return url
    from app.settings import settings
    url = settings.migration_database_url or settings.database_url
    return url.get_secret_value()


# audit_events' monthly partitions (migration 0013) are made at run time,
# not by the models: the drift check leaves them out
AUDIT_PARTITION = re.compile(r"^audit_events_(\d{4}_\d{2}|default)$")


def _include_name(name, type_, parent_names) -> bool:
    return not (type_ == "table" and name and AUDIT_PARTITION.match(name))


def _configure(**kwargs) -> None:
    context.configure(
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_name=_include_name,
        **kwargs,
    )


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it."""
    _configure(url=_url(), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def _run_sync(connection) -> None:
    # SQLite can't ALTER most things in place; batch mode copies the table.
    _configure(connection=connection, render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        if connection.dialect.name == "postgresql":
            # Several API replicas start at once and each runs the
            # migrations (Dockerfile): one at a time, and each after the
            # first finds nothing left to do (ADR 0051). Held until commit.
            connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": MIGRATION_LOCK})
        context.run_migrations()


async def _run_async() -> None:
    # `-x ssl=disable` for a local Postgres; otherwise the DATABASE_SSL setting
    engine = build_engine(_url(), pooled=False, ssl=context.get_x_argument(as_dictionary=True).get("ssl"))
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_sync)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(_run_async())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
