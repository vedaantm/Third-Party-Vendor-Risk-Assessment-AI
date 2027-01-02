# backend/app/db/partitions.py

"""
audit_events' monthly partitions (migration 0013, ADR 0051).

ensure() makes this month's partition and the next MONTHS_AHEAD, through
the owner-only vendoriq_audit_partition function. It runs at every start
(scripts/audit_partitions.py), so a year of partitions always exists; an
event past them lands in audit_events_default, and is moved into its own
month's partition when that is made. SQLite (tests) has no partitions.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MONTHS_AHEAD = 12

_ENSURE = text(
    """
    SELECT vendoriq_audit_partition(m) FROM generate_series(
        date_trunc('month', now() AT TIME ZONE 'UTC'),
        date_trunc('month', now() AT TIME ZONE 'UTC') + make_interval(months => :ahead),
        interval '1 month'
    ) AS m
    """
)

_LIST = text(
    """
    SELECT c.relname FROM pg_inherits i
    JOIN pg_class c ON c.oid = i.inhrelid
    WHERE i.inhparent = 'public.audit_events'::regclass
    ORDER BY c.relname
    """
)


async def ensure(session: AsyncSession, months_ahead: int = MONTHS_AHEAD) -> list[str]:
    """Run as the owner; returns every partition's name. Commits."""
    if session.get_bind().dialect.name != "postgresql":
        return []
    await session.execute(_ENSURE, {"ahead": months_ahead})
    names = [row[0] for row in await session.execute(_LIST)]
    await session.commit()
    return names
