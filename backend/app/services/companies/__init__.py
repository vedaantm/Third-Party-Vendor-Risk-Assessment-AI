# backend/app/services/companies/__init__.py

"""
Which company is being evaluated (ADR 0023): looked up in a directory
built from Wikidata, the SEC and GLEIF, never guessed by a model.

    search(db, text)   candidates for the picker: listed companies from the
                       directory first, then registered companies from GLEIF
    get(db, id)        one company by the id the picker returned
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.log import get_logger
from app.services.companies import gleif
from app.services.companies.directory import SEARCH_LIMIT, load

log = get_logger(__name__)

MIN_QUERY_CHARS = 2
MIN_GLEIF_QUERY_CHARS = 3  # GLEIF matches inside names; shorter text matches everything


async def search(db: AsyncSession, text: str) -> dict:
    text = " ".join(text.split())
    index = await load(db)
    if len(text) < MIN_QUERY_CHARS:
        return {
            "companies": [],
            "registered_search": "skipped",
            "directory": index.status(),
        }

    listed = [e.as_dict() for e in index.search(text)]
    registered: list[dict] = []
    registered_search = "skipped"
    if len(text) >= MIN_GLEIF_QUERY_CHARS:
        try:
            known = {c["lei"] for c in listed if c["lei"]}
            registered = [c for c in await gleif.search(text) if c["lei"] not in known]
            registered_search = "ok"
        except gleif.Unavailable as e:
            log.warning("companies.gleif_unavailable", error=str(e))
            registered_search = "unavailable"
    return {
        "companies": (listed + registered)[: SEARCH_LIMIT * 2],
        "registered_search": registered_search,
        "directory": index.status(),
    }


async def get(db: AsyncSession, company_id: str) -> dict | None:
    """The company for an id from search(), or None. Raises gleif.Unavailable for an LEI id."""
    if company_id.startswith("lei:"):
        return await gleif.get(company_id.removeprefix("lei:"))
    entry = (await load(db)).get(company_id)
    return entry.as_dict() if entry else None
