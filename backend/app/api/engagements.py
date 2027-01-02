# backend/app/api/engagements.py
"""
Vendor engagements and the vendor portal (ADR 0005)
====================================================

Client side (a signed-in user; org_id from the access token, app/auth.py):
    POST /engagements               create one; the invite link is returned ONCE
    GET  /engagements               list, with documents and parse status
    GET  /engagements/{id}          one engagement, with documents
    POST /engagements/{id}/invite   issue a new link (the old one stops working)

Vendor side (the invite token is the only credential; no sign-in):
    GET  /portal                    the engagement and the files uploaded so far
    POST /portal/documents          multipart upload of one PDF

The token never travels in a URL. The invite link carries it in the
fragment (`<frontend>/portal#<token>`), which browsers don't send to any
server, and the portal page passes it on as `Authorization: Invite <token>`.
So the token can't end up in access logs, request logs, trace spans
(`http.target`, `http.url`), proxy logs, browser history or a Referer header.

Only the SHA-256 of an invite token is stored. An unknown, expired or
closed link, or one for another org, returns 404 (never 403), so a caller
can't tell a wrong token from a missing engagement. Every query goes
through a repository (app/db/repositories.py), which filters by the tenant
context's org, never one taken from a request (ADR 0011): on the client side
it is the signed-in user's, set by get_principal; on the portal it is the
org of the engagement the invite token opens, entered by
_engagement_for_token.

The two sides are separate routers: client_router is registered behind
get_principal, portal_router is not (main_api.register_routes).
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import uploads
from app.auth import CurrentPrincipal
from app.authz import require
from app.db import tenant
from app.db.database import get_db
from app.db.models import VendorDocument, VendorEngagement
from app.db.repositories import (
    AuditRepository,
    DocumentRepository,
    EngagementRepository,
    find_engagement_by_invite,
)
from app.log import get_logger
from app.services import storage
from app.services.documents import pipeline as document_pipeline
from app.settings import settings

client_router = APIRouter()
portal_router = APIRouter()
log = get_logger(__name__)

NOT_FOUND = "Not found"
DEFAULT_PORTAL_ORIGIN = "http://localhost:5173"  # same default as main_api CORS
MIN_INVITE_DAYS, MAX_INVITE_DAYS = 1, 90
LONG_EXPIRY_DAYS = 30  # longer invites need acknowledge_long_expiry
LONG_EXPIRY_MESSAGE = (
    f"Invites longer than {LONG_EXPIRY_DAYS} days need acknowledge_long_expiry"
)


DB = Annotated[AsyncSession, Depends(get_db)]


# ─── Invite tokens ────────────────────────────────────────────────────────────


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


INVITE_SCHEME = "invite"


def invite_token(
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str:
    """
    The token from `Authorization: Invite <token>`. A missing or malformed
    header is a 404 like a wrong token, so nothing tells them apart.
    """
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    if scheme.lower() != INVITE_SCHEME or not token:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return token


InviteToken = Annotated[str, Depends(invite_token)]


class InviteOptions(BaseModel):
    """
    The client picks how long a link works: 1 to 90 days, or INVITE_TTL_HOURS
    (default 7 days) when omitted. More than 30 days must be acknowledged.
    """

    # extra="forbid": org_id (or anything else) in the body is rejected
    model_config = ConfigDict(extra="forbid")

    expires_in_days: int | None = Field(
        default=None, ge=MIN_INVITE_DAYS, le=MAX_INVITE_DAYS
    )
    acknowledge_long_expiry: bool = False

    @model_validator(mode="after")
    def _long_expiry_acknowledged(self) -> "InviteOptions":
        days = self.expires_in_days
        if (
            days is not None
            and days > LONG_EXPIRY_DAYS
            and not self.acknowledge_long_expiry
        ):
            raise ValueError(LONG_EXPIRY_MESSAGE)
        return self

    def ttl(self) -> timedelta:
        if self.expires_in_days is None:
            return timedelta(hours=settings.invite_ttl_hours)
        return timedelta(days=self.expires_in_days)

    def is_long(self) -> bool:
        return (self.expires_in_days or 0) > LONG_EXPIRY_DAYS


def _new_invite(options: InviteOptions) -> tuple[str, str, datetime]:
    """(token, its hash, expiry). The token itself is never stored."""
    token = secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + options.ttl()
    return token, hash_token(token), expires


def _portal_origin() -> str:
    """The frontend origin (first CORS origin), where the portal page lives."""
    raw = settings.cors_allow_origins or ""
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    return origins[0] if origins else DEFAULT_PORTAL_ORIGIN


def _invite_payload(token: str, expires: datetime, options: InviteOptions) -> dict:
    # In the fragment, never the path: browsers don't send it to the server
    path = f"/portal#{token}"
    # Not persisted yet (no column until a later migration); returned so the
    # client has a record of the acknowledgement.
    acknowledged = datetime.now(UTC).isoformat() if options.is_long() else None
    return {
        "invite_token": token,
        "invite_path": path,
        "invite_url": _portal_origin() + path,
        "invite_expires_at": expires.isoformat(),
        "long_expiry_acknowledged_at": acknowledged,
    }


def _aware(value: datetime) -> datetime:
    """SQLite drops the timezone; every stored datetime is UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ─── Serialisation (never includes invite_token_hash) ─────────────────────────


def _document_dict(doc: VendorDocument, *, client: bool) -> dict:
    data = {
        "id": doc.id,
        "filename": doc.filename,
        "kind": doc.kind,
        "content_type": doc.content_type,
        "size_bytes": doc.size_bytes,
        "sha256": doc.sha256,
        "parse_status": doc.parse_status,
        "parse_error": doc.parse_error,
        "created_at": _aware(doc.created_at).isoformat(),
    }
    if client:
        data["evidence_tier"] = doc.evidence_tier
        data["extracted"] = doc.extracted
    return data


def _engagement_dict(
    eng: VendorEngagement, docs: list[VendorDocument], *, client: bool
) -> dict:
    data = {
        "vendor_name": eng.vendor_name,
        "company_name": eng.company_name,
        "status": eng.status,
        "invite_expires_at": _aware(eng.invite_expires_at).isoformat(),
        "created_at": _aware(eng.created_at).isoformat(),
        "documents": [_document_dict(d, client=client) for d in docs],
    }
    if client:
        data = {"id": eng.id, **data}
    return data


# ─── Lookups ──────────────────────────────────────────────────────────────────


async def _engagement_or_404(db: AsyncSession, engagement_id: str) -> VendorEngagement:
    """The caller's engagement, or 404 (another org's looks missing)."""
    eng = await EngagementRepository(db).get(engagement_id)
    if eng is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return eng


async def _engagement_for_token(db: AsyncSession, token: str) -> VendorEngagement:
    """
    The engagement a live invite token opens, or 404. Its org becomes the
    request's tenant context, so everything after this is scoped to it.
    """
    eng = await find_engagement_by_invite(db, hash_token(token))
    if (
        eng is None
        or eng.status == "closed"
        or _aware(eng.invite_expires_at) <= datetime.now(UTC)
    ):
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    await tenant.enter_org(db, eng.org_id)
    return eng


# ─── Client side ──────────────────────────────────────────────────────────────


class EngagementCreate(InviteOptions):
    vendor_name: str = Field(min_length=1, max_length=255)
    company_name: str = Field(min_length=1, max_length=255)

    @field_validator("vendor_name", "company_name")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


@client_router.post("/engagements", status_code=201, dependencies=[require("can_run")])
async def create_engagement(
    body: EngagementCreate,
    principal: CurrentPrincipal,
    db: DB,
):
    """Create an engagement. The response is the only place the invite link appears."""
    token, token_hash, expires = _new_invite(body)
    eng = VendorEngagement(
        vendor_name=body.vendor_name,
        company_name=body.company_name,
        invite_token_hash=token_hash,
        invite_expires_at=expires,
    )
    EngagementRepository(db).add(eng)  # stamps the caller's org
    await db.flush()
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="engagement.created",
        target_type="engagement",
        target_id=eng.id,
        details={
            "vendor_name": eng.vendor_name,
            "invite_expires_at": expires.isoformat(),
        },
    )
    await db.commit()
    log.info("engagement.created", engagement_id=eng.id)
    return {
        **_engagement_dict(eng, [], client=True),
        **_invite_payload(token, expires, body),
    }


@client_router.get("/engagements", dependencies=[require("can_view")])
async def list_engagements(
    db: DB,
):
    engagements = await EngagementRepository(db).newest_first()
    by_engagement: dict[str, list[VendorDocument]] = {}
    for doc in await DocumentRepository(db).all_oldest_first():
        by_engagement.setdefault(doc.engagement_id, []).append(doc)
    return [
        _engagement_dict(e, by_engagement.get(e.id, []), client=True)
        for e in engagements
    ]


@client_router.get("/engagements/{engagement_id}", dependencies=[require("can_view")])
async def get_engagement(
    engagement_id: str,
    db: DB,
):
    eng = await _engagement_or_404(db, engagement_id)
    docs = await DocumentRepository(db).for_engagement(eng.id)
    return _engagement_dict(eng, docs, client=True)


@client_router.post(
    "/engagements/{engagement_id}/invite", dependencies=[require("can_run")]
)
async def reissue_invite(
    engagement_id: str,
    principal: CurrentPrincipal,
    db: DB,
    body: InviteOptions | None = None,
):
    """A new invite link with a fresh expiry; the previous link stops working."""
    options = body or InviteOptions()
    eng = await _engagement_or_404(db, engagement_id)
    token, token_hash, expires = _new_invite(options)
    eng.invite_token_hash = token_hash
    eng.invite_expires_at = expires
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="engagement.invite_reissued",
        target_type="engagement",
        target_id=eng.id,
        details={"invite_expires_at": expires.isoformat()},
    )
    await db.commit()
    log.info("engagement.invite_reissued", engagement_id=eng.id)
    return {"id": eng.id, **_invite_payload(token, expires, options)}


# ─── Vendor portal ────────────────────────────────────────────────────────────


@portal_router.get("/portal")
async def portal(
    token: InviteToken,
    db: DB,
):
    eng = await _engagement_for_token(db, token)
    docs = await DocumentRepository(db).for_engagement(eng.id)
    return _engagement_dict(eng, docs, client=False)


def _display_filename(raw: str | None) -> str:
    """The client's name for display only; never used as a path."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    return (name or "document.pdf")[:255]


async def _queue_parse(
    background_tasks: BackgroundTasks, document_id: str, org_id: str
) -> None:
    """
    Parse the document outside this request. With WORKFLOW_ENGINE=temporal
    a worker does it (ADR 0050), so no API process holds the job; if
    Temporal can't be reached the row stays pending, and the next API or
    worker start queues it (pipeline.requeue_pending). Inline: a
    background task in this process, as before.
    """
    if settings.workflow_engine != "temporal":
        background_tasks.add_task(document_pipeline.parse_document, document_id, org_id)
        return
    from app.workflows import client as workflow_client

    try:
        await workflow_client.start_parse(document_id, org_id)
    except workflow_client.Unavailable:
        log.error("document.parse_not_queued", document_id=document_id)


async def _claim_failed_for_reparse(db: AsyncSession, doc: VendorDocument) -> bool:
    """Move a failed document back to pending, once (see the repository)."""
    if doc.parse_status != "failed":
        return False
    claimed = await DocumentRepository(db).claim_failed_for_reparse(doc.id)
    await db.commit()
    if claimed:
        doc.parse_status, doc.parse_error = "pending", None
    return claimed


# The body is read by app/api/uploads.py, not declared as an UploadFile, so
# the schema is spelled out for the OpenAPI docs.
UPLOAD_REQUEST_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file"],
                "properties": {"file": {"type": "string", "format": "binary"}},
            }
        }
    },
}


@portal_router.post(
    "/portal/documents",
    status_code=201,
    openapi_extra={"requestBody": UPLOAD_REQUEST_BODY},
)
async def upload_document(
    token: InviteToken,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DB,
):
    """
    Upload one PDF in the multipart field `file`. It must be declared as a
    PDF and start with the PDF magic bytes. The same file uploaded again to
    this engagement returns the existing record (200) instead of a copy; if
    that record's parse failed, it is parsed again (`reparse_queued`). New
    files are parsed in the background.

    The token is checked before the body is read, and the body is streamed
    with the size limit enforced as it arrives (app/api/uploads.py): a bad
    token or an oversize file never gets written in full anywhere.
    """
    eng = await _engagement_for_token(db, token)  # enters the engagement's org
    org_id = eng.org_id
    # Don't hold a pooled connection while a slow client uploads
    await db.commit()

    store = storage.store()
    received = await uploads.receive_pdf(
        request, limit=settings.max_upload_bytes, temp_dir=store.incoming_dir()
    )
    engagement_id = eng.id  # a rollback below would expire `eng`
    documents = DocumentRepository(db)
    try:
        duplicate = await documents.find_duplicate(engagement_id, received.sha256)
        if duplicate is None:
            doc = VendorDocument(
                engagement_id=engagement_id,
                filename=_display_filename(received.filename),
                content_type="application/pdf",
                size_bytes=received.size,
                sha256=received.sha256,
            )
            # Server-generated key; the client's filename never reaches the path
            doc.id = str(uuid.uuid4())
            key = doc.storage_key = f"{org_id}/{engagement_id}/{doc.id}.pdf"
            await store.put(received.path, key)

            documents.add(doc)  # stamps the engagement's org
            try:
                # Inside the try: its flush is where a duplicate shows up
                await AuditRepository(db).record(
                    actor=f"vendor:{engagement_id}",
                    action="document.uploaded",
                    target_type="vendor_document",
                    target_id=doc.id,
                    details={
                        "filename": doc.filename,
                        "sha256": doc.sha256,
                        "size_bytes": doc.size_bytes,
                    },
                )
                await db.commit()  # before the parser runs, so it can load the row
            except IntegrityError:
                # The same file, uploaded at the same moment, got there first
                # (uq_vendor_documents_engagement_sha256): answer with its row
                await db.rollback()
                await store.delete(key)
                duplicate = await documents.find_duplicate(
                    engagement_id, received.sha256
                )
                if duplicate is None:
                    raise
            except Exception:
                await store.delete(key)
                raise
            else:
                await _queue_parse(background_tasks, doc.id, org_id)
                log.info(
                    "document.uploaded",
                    engagement_id=engagement_id,
                    document_id=doc.id,
                    size_bytes=received.size,
                )
                return {
                    **_document_dict(doc, client=False),
                    "duplicate": False,
                    "reparse_queued": False,
                }

        # The same file again. If its parse failed, this is the vendor's
        # retry: restore the stored copy (a missing file may be why it
        # failed) and parse it again.
        reparse = await _claim_failed_for_reparse(db, duplicate)
        if reparse:
            await store.put(received.path, duplicate.storage_key)
            await _queue_parse(background_tasks, duplicate.id, org_id)
            log.info("document.reparse_queued", document_id=duplicate.id)
        return JSONResponse(
            status_code=200,
            content={
                **_document_dict(duplicate, client=False),
                "duplicate": True,
                "reparse_queued": reparse,
            },
        )
    finally:
        received.path.unlink(missing_ok=True)  # gone already once moved
