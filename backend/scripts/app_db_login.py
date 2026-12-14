# backend/scripts/app_db_login.py
"""
Let the app's database role (vendoriq_app) sign in, with the password in
DATABASE_URL. Run as the tables' owner, MIGRATION_DATABASE_URL, after
`alembic upgrade head` (ADR 0012). The Docker image runs it on start; for
Supabase, run it once by hand:

    cd backend && uv run python -m scripts.app_db_login

With no MIGRATION_DATABASE_URL set it does nothing: the app then connects
as whatever DATABASE_URL says, and refuses to start if that role would skip
row-level security.
"""

import asyncio
import sys

from app.db.rls import grant_app_login
from app.settings import settings


def main() -> int:
    if settings.migration_database_url is None:
        print("app_db_login: MIGRATION_DATABASE_URL is not set; nothing to do.")
        return 0
    asyncio.run(
        grant_app_login(
            settings.migration_database_url.get_secret_value(),
            settings.database_url.get_secret_value(),
        )
    )
    print("app_db_login: vendoriq_app can sign in.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
