# backend/scripts/refresh_companies.py

"""
Download the company directory and write it to the database (ADR 0023):

    make companies-refresh            # or: cd backend && uv run python -m scripts.refresh_companies

Reads Wikidata and the SEC (about 30 seconds), merges them, and replaces
the companies table in one transaction. Connects as the database owner
(MIGRATION_DATABASE_URL, else DATABASE_URL): the app itself may only read
the table. Run it weekly; the app flags a directory older than 30 days.

Exit codes: 0 written, 1 a source failed or the result was refused (the
old directory is kept either way).
"""

import argparse
import asyncio
import sys

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.database import build_engine
from app.log import get_logger
from app.services.companies import build, refresh
from app.settings import settings

log = get_logger("scripts.refresh_companies")


async def run(force: bool) -> int:
    with httpx.Client(follow_redirects=True) as client:
        records = build.fetch(client)
    secret = settings.migration_database_url or settings.database_url
    engine = build_engine(secret.get_secret_value(), pooled=False)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            return await refresh.write(db, records, force=force)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the company directory")
    parser.add_argument(
        "--force",
        action="store_true",
        help="write even if the new directory is much smaller",
    )
    args = parser.parse_args(argv)
    try:
        written = asyncio.run(run(args.force))
    except (build.SourceError, refresh.RefreshRefused) as e:
        log.error("companies.refresh_failed", error=str(e))
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"company directory: {written} companies written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
