# backend/app/api/api_keys.py
"""
API keys for integrations (Phase 1 item 10, ADR 0015)
=====================================================

    GET    /api-keys        the org's keys (never the keys themselves)
    POST   /api-keys        create one; the key is in this response only
    DELETE /api-keys/{id}   revoke it; it stops working at once

All three need can_manage_api_keys (org_admin), so a key can't manage
keys. Creating one also needs a recent sign-in (step-up, ADR 0014): a key
is a credential, and an unattended tab shouldn't be able to mint one.

An integration sends its key as `Authorization: Bearer viq_…` and gets
only what the key was given: can_view, can_run, or both.
"""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.decisions import RecentPrincipal
from app.auth import CurrentPrincipal
from app.authz import require
from app.db.database import get_db
from app.db.models import ApiKey
from app.db.repositories import ApiKeyRepository, AuditRepository
from app.log import get_logger
from app.services import api_keys

log = get_logger(__name__)

router = APIRouter(tags=["api-keys"])
DB = Annotated[AsyncSession, Depends(get_db)]
MANAGE = [require("can_manage_api_keys")]
NOT_FOUND = "API key not found"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)  # SQLite drops the zone; stored as UTC
    return value.astimezone(UTC).isoformat()


def _out(key: ApiKey) -> dict:
    return {
        "id": key.id,
        "name": key.name,
        "prefix": key.prefix,
        "permissions": list(key.permissions),
        "created_by": key.created_by,
        "created_at": _iso(key.created_at),
        "last_used_at": _iso(key.last_used_at),
        "revoked_at": _iso(key.revoked_at),
    }


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    permissions: list[Literal["can_view", "can_run"]] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name can't be blank")
        return value

    @field_validator("permissions")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        return sorted(set(value))


@router.get("/api-keys", dependencies=MANAGE)
async def list_api_keys(db: DB):
    return {"api_keys": [_out(k) for k in await ApiKeyRepository(db).list()]}


@router.post("/api-keys", status_code=201, dependencies=MANAGE)
async def create_api_key(body: ApiKeyIn, principal: RecentPrincipal, db: DB):
    key = api_keys.new_key()
    row = ApiKeyRepository(db).add(
        ApiKey(
            name=body.name,
            prefix=api_keys.prefix_of(key),
            key_hash=api_keys.key_hash(key),
            permissions=body.permissions,
            created_by=principal.user_id,
        )
    )
    await db.flush()
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="api_key.created",
        target_type="api_key",
        target_id=row.id,
        details={
            "name": row.name,
            "prefix": row.prefix,
            "permissions": body.permissions,
        },
    )
    log.info("api_keys.created", api_key_id=row.id, permissions=body.permissions)
    # The only time the key is shown: it isn't stored, only its hash
    return {**_out(row), "key": key}


@router.delete("/api-keys/{key_id}", dependencies=MANAGE)
async def revoke_api_key(key_id: str, principal: CurrentPrincipal, db: DB):
    row = await ApiKeyRepository(db).get(key_id)
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if row.revoked_at is None:  # revoking twice changes nothing
        row.revoked_at = datetime.now(UTC)
        row.revoked_by = principal.user_id
        await db.flush()
        await AuditRepository(db).record(
            actor=principal.user_id,
            action="api_key.revoked",
            target_type="api_key",
            target_id=row.id,
            details={"name": row.name, "prefix": row.prefix},
        )
        log.info("api_keys.revoked", api_key_id=row.id)
    return _out(row)
