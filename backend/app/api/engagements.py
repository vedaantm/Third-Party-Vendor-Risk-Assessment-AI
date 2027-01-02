# backend/app/api/engagements.py
"""
Vendor engagements and the vendor portal (ADR 0005)
====================================================

Client side (a signed-in user; org_id from the access token, app/auth.py):
    POST /engagements               create one; the invite link is returned ONCE
    GET  /engagements               list, with documents and parse status
    GET  /engagements/{id}          one engagement, with documents
    POST /engagements/{id}/invite   issue a new link (the old one stops working)

    POST /engagements/{id}/contacts            invite a vendor contact by email
    GET  /engagements/{id}/contacts            the engagement's contacts
    DELETE /engagements/{id}/contacts/{cid}    revoke one
    POST /engagements/{id}/documents/{doc}/registry-check
                                    an analyst's check of an ISO certificate
                                    on its public register

Vendor side (an invite link, or a vendor contact's sign-in, ADR 0052):
    GET  /portal                    the engagement and the files uploaded so far
    POST /portal/documents          multipart upload of one PDF
    POST /portal/documents/upload-url
                                    a presigned form to send one PDF straight
                                    to the bucket (DOCUMENT_STORAGE=s3)
    POST /portal/documents/uploads/{upload_id}/complete
                                    check, scan and register that upload

Every file, whichever way it came, is size- and type-checked and scanned
for malware (app/services/malware.py) before it is kept: an infected file
is refused (422) and audited, and one that can't be scanned is refused
(503), never kept unscanned.

A portal caller is one of two (portal_caller):
    Authorization: Invite <token>   the invite link's token, as before
    Authorization: Bearer <jwt>     a Keycloak user with the vendor_contact
                                    role, whose one active engagement_contacts
                                    row names the engagement; OpenFGA checks
                                    can_answer_questionnaire on it, with the
                                    row as a contextual tuple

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
get_principal, portal_router is not (main_api.register_routes). A vendor
contact's token has no org role, so every client route refuses it (403).
"""

import asyncio
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import uploads
from app.auth import CurrentPrincipal, verified_person
from app.authz import (
    AuthorizationUnavailable,
    get_authorizer,
    relationship_object,
    require,
    vendor_contact_tuple,
)
from app.db import tenant
from app.db.database import get_db
from app.db.models import EngagementContact, VendorDocument, VendorEngagement
from app.db.repositories import (
    AuditRepository,
    ContactRepository,
    DocumentRepository,
    EngagementRepository,
    find_contact_by_user,
    find_engagement_by_invite,
)
from app.log import get_logger
from app.services import api_keys, keycloak_admin, malware, storage
from app.services.documents import pipeline as document_pipeline
from app.services.documents import registries
from app.services.documents.assessment import CORROBORATED, UNVERIFIED_DOCUMENT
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


# ─── Vendor contacts (ADR 0052) ───────────────────────────────────────────────

# Enough to refuse typos and header tricks; Keycloak checks the rest
EMAIL = r"^[^@\s<>,;:\"]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$"
# One answer for every conflict, so a caller can't tell another org's
# contact from an internal user from a busy contact of this org
CONTACT_CONFLICT = "This email can't be made a contact for this engagement"
CONTACTS_OFF = "Inviting vendor contacts by email isn't set up on this server"
KEYCLOAK_DOWN = "Vendor contacts can't be managed right now; try again shortly"


class ContactInvite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254, pattern=EMAIL)
    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)

    @field_validator("first_name", "last_name")
    @classmethod
    def _tidy(cls, value: str | None) -> str | None:
        return (value or "").strip() or None


def _contact_dict(contact: EngagementContact) -> dict:
    return {
        "id": contact.id,
        "email": contact.email,
        "status": contact.status,
        "invited_by": contact.invited_by,
        "created_at": _aware(contact.created_at).isoformat(),
        "revoked_at": _aware(contact.revoked_at).isoformat()
        if contact.revoked_at
        else None,
    }


async def _send_setup_email(user_id: str) -> bool:
    try:
        await keycloak_admin.admin().send_setup_email(
            user_id, redirect_uri=_portal_origin() + "/portal"
        )
        return True
    except keycloak_admin.AdminUnavailable as e:
        log.warning("engagement.contact_email_failed", error=str(e))
        return False


@client_router.post(
    "/engagements/{engagement_id}/contacts",
    status_code=201,
    dependencies=[require("can_run")],
)
async def invite_contact(
    engagement_id: str,
    body: ContactInvite,
    principal: CurrentPrincipal,
    db: DB,
):
    """
    Make the email a vendor contact for this engagement: a Keycloak user
    with the vendor_contact role (created if new), limited to this one
    engagement, sent an email to set their password. Inviting the same
    email again sends the email again (200). A contact answers for one
    engagement at a time.
    """
    eng = await _engagement_or_404(db, engagement_id)
    if not keycloak_admin.enabled():
        raise HTTPException(status_code=503, detail=CONTACTS_OFF)
    if eng.status == "closed":
        raise HTTPException(status_code=409, detail="The engagement is closed")
    eng_id, org_id = eng.id, eng.org_id
    await db.commit()  # no pooled connection held while Keycloak answers
    email = body.email.strip().lower()
    try:
        user = await keycloak_admin.admin().ensure_contact(
            email, org_id, body.first_name, body.last_name
        )
    except keycloak_admin.ContactConflict as e:
        log.info("engagement.contact_conflict", reason=str(e))
        raise HTTPException(status_code=409, detail=CONTACT_CONFLICT) from None
    except keycloak_admin.AdminUnavailable as e:
        log.warning("engagement.contact_keycloak_unavailable", error=str(e))
        raise HTTPException(status_code=503, detail=KEYCLOAK_DOWN) from None

    contacts = ContactRepository(db)
    current = await contacts.active_for_user(user.user_id)
    if current is not None:
        if current.engagement_id != eng_id:
            raise HTTPException(status_code=409, detail=CONTACT_CONFLICT)
        sent = await _send_setup_email(user.user_id)
        return JSONResponse(
            status_code=200,
            content={
                **_contact_dict(current),
                "email_sent": sent,
                "already_invited": True,
            },
        )
    contact = EngagementContact(
        engagement_id=eng_id,
        keycloak_user_id=user.user_id,
        email=email,
        invited_by=principal.user_id,
    )
    contacts.add(contact)
    try:
        await db.flush()
        await AuditRepository(db).record(
            actor=principal.user_id,
            action="engagement.contact_invited",
            target_type="engagement",
            target_id=eng_id,
            details={
                "contact_id": contact.id,
                "email": email,
                "new_user": user.created,
            },
        )
        await db.commit()
    except IntegrityError:
        # uq_engagement_contacts_active_user: active elsewhere (another org's
        # row, which row-level security hides, or a concurrent invite)
        await db.rollback()
        raise HTTPException(status_code=409, detail=CONTACT_CONFLICT) from None
    sent = await _send_setup_email(user.user_id)
    log.info("engagement.contact_invited", engagement_id=eng_id, email_sent=sent)
    return {**_contact_dict(contact), "email_sent": sent, "already_invited": False}


@client_router.get(
    "/engagements/{engagement_id}/contacts", dependencies=[require("can_view")]
)
async def list_contacts(engagement_id: str, db: DB):
    eng = await _engagement_or_404(db, engagement_id)
    return [
        _contact_dict(c) for c in await ContactRepository(db).for_engagement(eng.id)
    ]


@client_router.delete(
    "/engagements/{engagement_id}/contacts/{contact_id}",
    dependencies=[require("can_run")],
)
async def revoke_contact(
    engagement_id: str,
    contact_id: str,
    principal: CurrentPrincipal,
    db: DB,
):
    """
    The contact loses access at once (the portal reads the row on every
    request); their Keycloak role is then removed and their sessions ended,
    best effort.
    """
    eng = await _engagement_or_404(db, engagement_id)
    contact = await ContactRepository(db).get(contact_id)
    if contact is None or contact.engagement_id != eng.id:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if contact.status == "revoked":
        return _contact_dict(contact)
    contact.status = "revoked"
    contact.revoked_at = datetime.now(UTC)
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="engagement.contact_revoked",
        target_type="engagement",
        target_id=eng.id,
        details={"contact_id": contact.id, "email": contact.email},
    )
    await db.commit()
    out = _contact_dict(contact)
    if keycloak_admin.enabled():
        try:
            await keycloak_admin.admin().revoke_contact(contact.keycloak_user_id)
        except keycloak_admin.AdminUnavailable as e:
            log.warning("engagement.contact_role_not_removed", error=str(e))
    return out


# ─── ISO certificates on their public register (ADR 0052) ────────────────────


class RegistryCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registry: str = Field(description="One of the document's registry_lookups ids")
    outcome: Literal["confirmed", "not_found"]
    note: str = Field(default="", max_length=1000)


@client_router.post(
    "/engagements/{engagement_id}/documents/{document_id}/registry-check",
    dependencies=[require("can_run")],
)
async def check_registry(
    engagement_id: str,
    document_id: str,
    body: RegistryCheck,
    principal: CurrentPrincipal,
    db: DB,
):
    """
    Record an analyst's lookup of an ISO 27001 certificate on a public
    register. confirmed: VERIFIED_REGISTRY (only for a certificate the
    parse found current and clean, CORROBORATED). not_found:
    UNVERIFIED_DOCUMENT. The last check replaces an earlier one; every
    check is audited.
    """
    eng = await _engagement_or_404(db, engagement_id)
    doc = await DocumentRepository(db).get(document_id)
    if doc is None or doc.engagement_id != eng.id:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    extracted = doc.extracted or {}
    if doc.kind != "iso27001" or doc.parse_status != "parsed":
        raise HTTPException(
            status_code=409, detail="Only a parsed ISO 27001 certificate can be checked"
        )
    offered = {r["id"]: r for r in extracted.get("registry_lookups") or []}
    if body.registry not in offered:
        raise HTTPException(
            status_code=422,
            detail="registry must be one of the document's registry_lookups",
        )
    parsed_tier = (extracted.get("assessment") or {}).get("tier")
    if body.outcome == "confirmed" and parsed_tier != CORROBORATED:
        raise HTTPException(
            status_code=409,
            detail="Only a current certificate with verified quotes can be confirmed",
        )
    previous = doc.evidence_tier
    tier = "VERIFIED_REGISTRY" if body.outcome == "confirmed" else UNVERIFIED_DOCUMENT
    registry = registries.BY_ID[body.registry]
    check = {
        "registry": registry.id,
        "name": registry.name,
        "url": registry.url,
        "outcome": body.outcome,
        "note": body.note.strip(),
        "searched_for": offered[body.registry].get("search_for"),
        "checked_by": principal.user_id,
        "checked_at": datetime.now(UTC).isoformat(),
    }
    doc.registry_check = check
    doc.evidence_tier = tier
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="document.registry_checked",
        target_type="vendor_document",
        target_id=doc.id,
        details={**check, "previous_tier": previous, "tier": tier},
    )
    await db.commit()
    log.info("document.registry_checked", document_id=doc.id, outcome=body.outcome)
    return _document_dict(doc, client=True)


# ─── Vendor portal ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PortalCaller:
    engagement: VendorEngagement
    actor: str  # audit actor: "vendor:<engagement>" (invite) or "contact:<sub>"
    via: Literal["invite", "contact"]


async def _contact_caller(db: AsyncSession, token: str) -> PortalCaller:
    """
    A signed-in vendor contact. Any refusal, a bad or expired token
    included, is the portal's 404, as for a wrong invite; only Keycloak's
    keys being unreachable is a 503.
    """
    try:
        principal = await verified_person(token)
    except HTTPException as e:
        if e.status_code == 401:
            raise HTTPException(status_code=404, detail=NOT_FOUND) from None
        raise
    if keycloak_admin.CONTACT_ROLE not in principal.roles:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    contact = await find_contact_by_user(db, principal.user_id)
    # The token's org (the user's org_id attribute) must be the row's
    if contact is None or contact.org_id != principal.org_id:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    await tenant.enter_org(db, contact.org_id)
    eng = await EngagementRepository(db).get(contact.engagement_id)
    if eng is None or eng.status == "closed":
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    try:
        allowed = await get_authorizer().check(
            principal,
            "can_answer_questionnaire",
            relationship_object(eng.id),
            [vendor_contact_tuple(principal.user_id, eng.id)],
        )
    except AuthorizationUnavailable as e:
        log.warning(
            "authz.unavailable", permission="can_answer_questionnaire", error=str(e)
        )
        raise HTTPException(
            status_code=503,
            detail="Permissions can't be checked right now; try again shortly",
        ) from None
    if not allowed:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    structlog.contextvars.bind_contextvars(org_id=eng.org_id)
    return PortalCaller(eng, f"contact:{principal.user_id}", "contact")


async def portal_caller(
    db: DB,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> PortalCaller:
    """
    The engagement a portal request is for, its org entered as the
    request's tenant. `Invite <token>` or `Bearer <vendor contact token>`;
    anything else is 404, like a wrong token.
    """
    scheme, _, credential = (authorization or "").partition(" ")
    credential = credential.strip()
    scheme = scheme.lower()
    if scheme == INVITE_SCHEME and credential:
        eng = await _engagement_for_token(db, credential)
        return PortalCaller(eng, f"vendor:{eng.id}", "invite")
    if (
        scheme == "bearer"
        and credential
        and not api_keys.looks_like_api_key(credential)
    ):
        return await _contact_caller(db, credential)
    raise HTTPException(status_code=404, detail=NOT_FOUND)


Portal = Annotated[PortalCaller, Depends(portal_caller)]


@portal_router.get("/portal")
async def portal(
    caller: Portal,
    db: DB,
):
    eng = caller.engagement
    docs = await DocumentRepository(db).for_engagement(eng.id)
    return {
        **_engagement_dict(eng, docs, client=False),
        "signed_in_as": caller.via,
        "direct_upload": settings.document_storage == "s3",
        "max_upload_bytes": settings.max_upload_bytes,
    }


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

SCAN_UNAVAILABLE = "Uploads can't be checked for malware right now; try again shortly"


async def _scan(
    db: AsyncSession, received: uploads.ReceivedFile, engagement_id: str, actor: str
) -> None:
    """Refuse an infected file (422, audited) or one that can't be scanned (503)."""
    try:
        verdict = await malware.scan_file(received.path)
    except malware.ScanUnavailable:
        raise HTTPException(status_code=503, detail=SCAN_UNAVAILABLE) from None
    if verdict.clean:
        return
    await AuditRepository(db).record(
        actor=actor,
        action="document.malware_detected",
        target_type="engagement",
        target_id=engagement_id,
        details={
            "filename": _display_filename(received.filename),
            "sha256": received.sha256,
            "size_bytes": received.size,
            "signature": verdict.signature,
        },
    )
    await db.commit()
    log.warning("document.malware_refused", engagement_id=engagement_id)
    raise HTTPException(
        status_code=422,
        detail=f"The file was refused: a malware scan found {verdict.signature}",
    )


async def _register(
    db: AsyncSession,
    background_tasks: BackgroundTasks,
    caller: PortalCaller,
    received: uploads.ReceivedFile,
    engagement_id: str,
    org_id: str,
):
    """
    Keep one received, checked PDF: scan it, then store and record it, or
    answer with the copy this engagement already has. The temp file is
    always gone afterwards.
    """
    store = storage.store()
    documents = DocumentRepository(db)
    try:
        await _scan(db, received, engagement_id, caller.actor)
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
                    actor=caller.actor,
                    action="document.uploaded",
                    target_type="vendor_document",
                    target_id=doc.id,
                    details={
                        "filename": doc.filename,
                        "sha256": doc.sha256,
                        "size_bytes": doc.size_bytes,
                        "malware_scan": settings.malware_scan,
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
                return JSONResponse(
                    status_code=201,
                    content={
                        **_document_dict(doc, client=False),
                        "duplicate": False,
                        "reparse_queued": False,
                    },
                )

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


@portal_router.post(
    "/portal/documents",
    status_code=201,
    openapi_extra={"requestBody": UPLOAD_REQUEST_BODY},
)
async def upload_document(
    caller: Portal,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DB,
):
    """
    Upload one PDF in the multipart field `file`. It must be declared as a
    PDF and start with the PDF magic bytes, and pass the malware scan. The
    same file uploaded again to this engagement returns the existing record
    (200) instead of a copy; if that record's parse failed, it is parsed
    again (`reparse_queued`). New files are parsed in the background.

    The caller is checked before the body is read, and the body is streamed
    with the size limit enforced as it arrives (app/api/uploads.py): a bad
    token or an oversize file never gets written in full anywhere.
    """
    eng = caller.engagement
    engagement_id, org_id = eng.id, eng.org_id  # a rollback would expire `eng`
    # Don't hold a pooled connection while a slow client uploads
    await db.commit()
    received = await uploads.receive_pdf(
        request,
        limit=settings.max_upload_bytes,
        temp_dir=storage.store().incoming_dir(),
    )
    return await _register(
        db, background_tasks, caller, received, engagement_id, org_id
    )


# ── Direct uploads: the browser sends the file to the bucket (ADR 0052) ──


DIRECT_UNAVAILABLE = "direct_upload_unavailable"
# What is left under incoming/ this long is an upload never completed
INCOMING_MAX_AGE = timedelta(hours=24)


class DirectUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str | None = Field(default=None, max_length=255)


def _incoming_key(org_id: str, engagement_id: str, upload_id: str) -> str:
    """Server-made, and only ever from a canonical UUID: no path tricks."""
    return f"{storage.INCOMING_PREFIX}{org_id}/{engagement_id}/{upload_id}.pdf"


def _upload_id(raw: str) -> str:
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        raise HTTPException(status_code=404, detail=NOT_FOUND) from None
    if str(parsed) != raw.lower():
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return str(parsed)


@portal_router.post("/portal/documents/upload-url", status_code=201)
async def direct_upload_url(caller: Portal, db: DB, body: DirectUpload | None = None):
    """
    A presigned POST form for one PDF, sent by the browser straight to the
    bucket: the signature allows only this key, application/pdf and at most
    MAX_UPLOAD_BYTES, for DIRECT_UPLOAD_TTL_SECONDS. Then call the
    complete URL; nothing is kept until it passes the same checks and scan
    as a multipart upload. 409 direct_upload_unavailable with local
    storage: use POST /portal/documents.
    """
    eng = caller.engagement
    upload_id = str(uuid.uuid4())
    key = _incoming_key(eng.org_id, eng.id, upload_id)
    try:
        form = await storage.store().presign_upload(
            key, settings.max_upload_bytes, settings.direct_upload_ttl_seconds
        )
    except storage.DirectUploadUnavailable:
        raise HTTPException(status_code=409, detail=DIRECT_UNAVAILABLE) from None
    log.info("document.direct_upload_issued", engagement_id=eng.id)
    return {
        "upload_id": upload_id,
        "url": form.url,
        "fields": form.fields,
        "expires_at": form.expires_at.isoformat(),
        "max_bytes": settings.max_upload_bytes,
        "complete_path": f"/api/v1/portal/documents/uploads/{upload_id}/complete",
    }


@portal_router.post("/portal/documents/uploads/{upload_id}/complete", status_code=201)
async def complete_direct_upload(
    upload_id: str,
    caller: Portal,
    background_tasks: BackgroundTasks,
    db: DB,
    body: DirectUpload | None = None,
):
    """
    Check and keep a direct upload: read it back from incoming/, check its
    size and PDF magic bytes, hash it, scan it, and register it like a
    multipart upload (201 new, 200 duplicate). The incoming object is then
    removed, kept or not. 404 if there is no such upload for this
    engagement (or it was completed already).
    """
    upload_id = _upload_id(upload_id)
    eng = caller.engagement
    engagement_id, org_id = eng.id, eng.org_id
    await db.commit()
    store = storage.store()
    key = _incoming_key(org_id, engagement_id, upload_id)
    temp = store.incoming_dir() / f"{uuid.uuid4().hex}.part"
    try:
        try:
            await store.fetch_to(key, temp, settings.max_upload_bytes)
        except storage.DirectUploadUnavailable:
            raise HTTPException(status_code=409, detail=DIRECT_UNAVAILABLE) from None
        except storage.Missing:
            raise HTTPException(status_code=404, detail=NOT_FOUND) from None
        except ValueError:
            await store.delete(key)
            raise uploads.too_large(settings.max_upload_bytes) from None
        filename = (body or DirectUpload()).filename
        received = await asyncio.to_thread(_checked_file, temp, filename)
    except HTTPException as e:
        temp.unlink(missing_ok=True)
        if e.status_code == 415:
            await store.delete(key)
        raise
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    try:
        response = await _register(
            db, background_tasks, caller, received, engagement_id, org_id
        )
    except HTTPException as e:
        if e.status_code != 503:  # a scan that didn't run can be retried
            await store.delete(key)
        raise
    await store.delete(key)
    return response


def _checked_file(path: Path, filename: str | None) -> uploads.ReceivedFile:
    """A fetched upload as receive_pdf would have given it, or 415."""
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        head = handle.read(len(uploads.PDF_MAGIC))
        if not head.startswith(uploads.PDF_MAGIC):
            raise HTTPException(status_code=415, detail=uploads.NOT_A_PDF)
        hasher.update(head)
        size = len(head)
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
            size += len(chunk)
    return uploads.ReceivedFile(
        path=path, filename=filename, size=size, sha256=hasher.hexdigest()
    )
