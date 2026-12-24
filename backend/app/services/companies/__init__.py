# backend/app/services/companies/__init__.py

"""
Which company is being evaluated (ADR 0023): looked up in a directory
built from Wikidata, the SEC and GLEIF, never guessed by a model.

    search(db, text)   candidates for the picker: listed companies from the
                       directory first, then registered companies from GLEIF
    get(db, id)        one company by the id the picker returned
    identify(db, ...)  the VendorIdentity an evaluation runs on (ADR 0024)
"""

import dataclasses

from sqlalchemy.ext.asyncio import AsyncSession

from app.log import get_logger
from app.services.companies import gleif, identity
from app.services.companies.directory import SEARCH_LIMIT, load
from app.services.companies.identity import UNLISTED, VendorIdentity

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


# ── Identifying the vendor of an evaluation (ADR 0024) ────────────────────────


class IdentityError(Exception):
    """The request does not say which company to evaluate, or names one that does not exist."""


class ChoiceRequired(IdentityError):
    """The name matches companies in the directory: the caller must pick one, or say unlisted."""

    def __init__(self, vendor_name: str, candidates: list[dict]):
        self.candidates = candidates
        super().__init__(
            f"{vendor_name!r} matches {len(candidates)} "
            f"compan{'y' if len(candidates) == 1 else 'ies'} in the directory: "
            f"send the company_id of the one you mean, or company_id "
            f"{UNLISTED!r} to evaluate it as a company that is not listed"
        )


class UnknownCompany(IdentityError):
    pass


class NameMismatch(IdentityError):
    pass


class DirectoryNotReady(Exception):
    """The directory has never been refreshed: no company can be identified yet."""


async def identify(
    db: AsyncSession, vendor_name: str, company_id: str | None
) -> VendorIdentity:
    """
    The company an evaluation is about. Never guesses:

      company_id given      that exact company; its names must include vendor_name
      company_id "unlisted" evaluated by name only, as a company that is not listed
      no company_id         ChoiceRequired if the name matches any listed company,
                            else unlisted

    Raises IdentityError (the request is wrong), DirectoryNotReady, or
    gleif.Unavailable (for an LEI id while GLEIF is down).
    """
    if company_id == UNLISTED:
        return identity.unlisted(vendor_name)

    index = await load(db)
    if company_id is None:
        if not index.status()["ready"]:
            raise DirectoryNotReady
        matches = index.resolve(vendor_name)
        if matches:
            raise ChoiceRequired(vendor_name, [e.as_dict() for e in matches])
        return identity.unlisted(vendor_name)

    if company_id.startswith("lei:"):
        company = await gleif.get(company_id.removeprefix("lei:"))
        found = identity.registered(company) if company else None
    else:
        if not index.status()["ready"]:
            raise DirectoryNotReady
        entry = index.get(company_id)
        found = identity.listed(entry) if entry else None
    if found is None:
        raise UnknownCompany(f"no company has the id {company_id!r}")
    if not found.is_named(vendor_name):
        raise NameMismatch(
            f"vendor_name {vendor_name!r} is not a name of {found.name} "
            f"({company_id}); known names: {', '.join(found.names[:5])}"
        )
    # Evaluated under the name the caller gave, which is one of its names
    return dataclasses.replace(found, name=" ".join(vendor_name.split()))
