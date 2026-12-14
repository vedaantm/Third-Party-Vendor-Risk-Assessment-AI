# backend/app/db/tenant.py
"""
Which org the current code is working for (ADR 0011)
====================================================

One context variable holds the org for the request or background task
that is running. It is set in exactly three places:

    - get_principal (app/auth.py), from the verified access token;
    - the vendor portal, from the engagement its invite token opens;
    - tenant_scope(), around background work that was handed an org
      (the evaluation pipeline, a document parse).

Repositories (app/db/repositories.py) read it with require_org() and add the
org filter themselves, so a query can't forget it. Code with no org set
gets NoTenantError, not every org's rows.

Each asyncio task has its own copy of the variable, so concurrent requests
and pipelines can't see each other's org. Requests don't count on that
alone: main_api's request middleware clears it as each one starts and ends.

Postgres also learns the org: every transaction a session begins runs
`set_config('app.org_id', <org>, true)`, the parameterised form of
`SET LOCAL app.org_id = ...`. "Local" means it ends with the transaction,
so a pooled connection handed to the next request (Supabase's pooler, or
SQLAlchemy's own pool) never carries it over. Row-level security reads it
(migration 0005, ADR 0012), as a second guard behind the repository filter:
with no org set, every tenant table looks empty. SQLite has no such
setting, so there it is skipped.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

ORG_SETTING = "app.org_id"
_SET_ORG = text(f"SELECT set_config('{ORG_SETTING}', :org_id, true)")

_current_org: ContextVar[str | None] = ContextVar("vendoriq_org_id", default=None)


class NoTenantError(RuntimeError):
    """Tenant data was queried with no org set: a bug, never a 404."""


def _canonical(org_id: str) -> str:
    """The org as a canonical UUID string; anything else is refused."""
    if not isinstance(org_id, str):
        raise NoTenantError(
            f"org_id must be a UUID string, got {type(org_id).__name__}"
        )
    try:
        return str(uuid.UUID(org_id))
    except ValueError:
        raise NoTenantError("org_id is not a UUID") from None


def current_org() -> str | None:
    """The org set for this task, or None."""
    return _current_org.get()


def require_org() -> str:
    """The org set for this task; NoTenantError if there is none."""
    org = _current_org.get()
    if org is None:
        raise NoTenantError("no org is set for this request or task")
    return org


def bind_org(org_id: str) -> Token[str | None]:
    """
    Set the org for the rest of the current task (a request). Used where
    the org becomes known: the token check and the invite lookup.
    """
    return _current_org.set(_canonical(org_id))


def clear() -> None:
    """
    No org. main_api's request middleware calls this as each request starts
    and ends, so an org can't pass from one request to the next even where
    both run in one task (an in-process ASGI client, some servers).
    """
    _current_org.set(None)


@contextmanager
def tenant_scope(org_id: str) -> Iterator[str]:
    """Set the org for a block of background work, and restore it after."""
    token = _current_org.set(_canonical(org_id))
    try:
        yield _current_org.get()  # type: ignore[misc]
    finally:
        _current_org.reset(token)


async def enter_org(session: AsyncSession, org_id: str) -> str:
    """
    bind_org, and tell a transaction that is already open. The portal only
    learns its org from a query, so its first transaction began without one.
    """
    bind_org(org_id)
    org = require_org()
    if session.in_transaction():
        await session.run_sync(lambda s: _apply(s.connection(), org))
    return org


def _apply(connection: Connection, org: str) -> None:
    if connection.dialect.name == "postgresql":
        connection.execute(_SET_ORG, {"org_id": org})


@event.listens_for(Session, "after_begin")
def _set_local_org(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    """Every transaction starts knowing the task's org, if it has one."""
    org = _current_org.get()
    if org is not None:
        _apply(connection, org)
