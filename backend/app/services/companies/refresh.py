# backend/app/services/companies/refresh.py

"""
Writing a new directory (ADR 0023): all of it in one transaction, so
readers see the old directory or the new one, never half of each.

A new directory much smaller than the one it replaces is refused unless
forced: a source that quietly dropped half its rows would otherwise
take those companies out of every lookup.
"""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Company
from app.db.repositories import CompanyRepository
from app.log import get_logger
from app.services.companies.build import Record

log = get_logger(__name__)

MAX_SHRINK = 0.2  # refuse to lose more than a fifth of the directory at once


class RefreshRefused(Exception):
    pass


def _row(record: Record, now: datetime) -> Company:
    return Company(
        company_id=record.company_id,
        name=record.name[:512],
        names=record.names,
        country=record.country,
        cik=record.cik,
        lei=record.lei,
        websites=record.websites,
        listings=[listing.as_dict() for listing in record.listings],
        sources=record.sources,
        refreshed_at=now,
    )


async def write(db: AsyncSession, records: list[Record], *, force: bool = False) -> int:
    ids = [r.company_id for r in records]
    if len(ids) != len(set(ids)):
        raise RefreshRefused(
            "two records share a company_id; the directory was not changed"
        )
    repo = CompanyRepository(db)
    current = await repo.count()
    if current and len(records) < current * (1 - MAX_SHRINK) and not force:
        raise RefreshRefused(
            f"the new directory has {len(records)} companies, the current one {current}; "
            "refusing to lose more than a fifth at once (pass --force if that is right)"
        )
    now = datetime.now(UTC)
    try:
        # The count above began the transaction: delete and insert in it,
        # then commit once
        await repo.replace_all([_row(r, now) for r in records])
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    log.info("companies.refreshed", companies=len(records), previous=current)
    return len(records)
