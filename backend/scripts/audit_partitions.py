# backend/scripts/audit_partitions.py

"""
Make audit_events' monthly partitions for this month and the next twelve
(app/db/partitions.py, ADR 0051).

    python -m scripts.audit_partitions        (make migrate; the container, at start)

Connects as the database owner (MIGRATION_DATABASE_URL, else
DATABASE_URL): only the owner may create tables. Running it again makes
only what is missing.
"""

import asyncio
import sys

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import partitions
from app.db.database import build_engine
from app.log import get_logger
from app.settings import settings

log = get_logger("scripts.audit_partitions")


async def run() -> list[str]:
    secret = settings.migration_database_url or settings.database_url
    engine = build_engine(secret.get_secret_value(), pooled=False)
    try:
        async with async_sessionmaker(engine)() as db:
            return await partitions.ensure(db)
    finally:
        await engine.dispose()


def main() -> int:
    try:
        names = asyncio.run(run())
    except Exception as e:
        log.exception("audit.partitions_failed")
        print(f"error: {e}", file=sys.stderr)
        return 1
    months = sorted(n for n in names if n != "audit_events_default")
    log.info(
        "audit.partitions_ready",
        months=len(months),
        newest=months[-1] if months else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
