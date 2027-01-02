# backend/app/db/repositories.py
"""
Every database query the app makes (ADR 0011)
=============================================

Routes and services never build SQL; they call these classes. A static test
(tests/test_tenant.py) fails if a module outside app/db imports a query
builder (select, update, delete, insert, text) or calls execute().

Tenant repositories take only a session. The org comes from the tenant
context (app/db/tenant.py), set from the verified token, never from a
caller, and every query and every new row gets it here:

    jobs = JobRepository(db)
    job = await jobs.get(job_id)     # another org's job is None, like a missing one

A tenant repository built with no org set raises NoTenantError.

Four things are deliberately not scoped to one org, and are named so:

    CertCacheRepository           shared public data (ADR 0010), no org_id
    find_engagement_by_invite()   the portal's lookup: the invite token,
                                  unique across orgs, is what names the org
    find_contact_by_user()        the same for a signed-in vendor contact:
                                  their Keycloak user id names the org
    MaintenanceRepository         startup recovery, which spans every org

On Postgres, row-level security (migration 0005, ADR 0012) enforces the
same org filter a second time, in the database. The two cross-org paths go
through narrow SECURITY DEFINER functions there.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, delete, desc, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import tenant
from app.db.models import (
    ApiKey,
    AuditChainHead,
    AuditEvent,
    CertCache,
    Company,
    Decision,
    EngagementContact,
    Evaluation,
    Job,
    QuestionnaireAnswer,
    VendorDocument,
    VendorEngagement,
)


class _TenantRepository:
    """Holds the session and the org; subclasses add the queries."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.org_id = tenant.require_org()

    def _own(self, row: Any) -> Any:
        """A new row, stamped with this org whatever it was given."""
        row.org_id = self.org_id
        self.session.add(row)
        return row


def _is_postgres(session: AsyncSession) -> bool:
    """Row-level security and its functions exist only on Postgres."""
    return session.get_bind().dialect.name == "postgresql"


def _canonical_uuid(raw: str) -> str | None:
    """
    A UUID-typed id in canonical form, or None. Native uuid on Postgres
    fails in the driver on a malformed id (a 500) instead of matching nothing.
    """
    try:
        return str(uuid.UUID(raw))
    except (ValueError, TypeError, AttributeError):
        return None


# ─── Evaluations and jobs ─────────────────────────────────────────────────────


class JobRepository(_TenantRepository):
    def add(self, job: Job) -> Job:
        return self._own(job)

    async def get(self, job_id: str) -> Job | None:
        result = await self.session.execute(
            select(Job).where(Job.org_id == self.org_id, Job.job_id == job_id)
        )
        return result.scalar_one_or_none()

    async def recent(self, limit: int) -> Sequence[Job]:
        result = await self.session.execute(
            select(Job)
            .where(Job.org_id == self.org_id)
            .order_by(desc(Job.created_at))
            .limit(limit)
        )
        return result.scalars().all()

    async def update(self, job_id: str, **values: Any) -> None:
        await self.session.execute(
            update(Job)
            .where(Job.org_id == self.org_id, Job.job_id == job_id)
            .values(**values)
        )


class EvaluationRepository(_TenantRepository):
    def add(self, evaluation: Evaluation) -> Evaluation:
        return self._own(evaluation)

    async def get(self, evaluation_id: str) -> Evaluation | None:
        result = await self.session.execute(
            select(Evaluation).where(
                Evaluation.org_id == self.org_id,
                Evaluation.evaluation_id == evaluation_id,
            )
        )
        return result.scalar_one_or_none()

    async def recent(self, limit: int) -> Sequence[Evaluation]:
        result = await self.session.execute(
            select(Evaluation)
            .where(Evaluation.org_id == self.org_id)
            .order_by(desc(Evaluation.created_at))
            .limit(limit)
        )
        return result.scalars().all()

    async def get_for_decision(self, evaluation_id: str) -> Evaluation | None:
        """
        The evaluation, locked until the transaction ends (SELECT ... FOR
        UPDATE; SQLite has no row locks and ignores it). Two approvers
        deciding at the same moment take turns, so the rules always see
        every earlier decision (ADR 0014).
        """
        result = await self.session.execute(
            select(Evaluation)
            .where(
                Evaluation.org_id == self.org_id,
                Evaluation.evaluation_id == evaluation_id,
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()


class DecisionRepository(_TenantRepository):
    """Append-only: add and read. There is no update or delete (ADR 0014)."""

    def add(self, decision: Decision) -> Decision:
        return self._own(decision)

    async def for_evaluation(self, evaluation_id: str) -> list[Decision]:
        result = await self.session.execute(
            select(Decision)
            .where(
                Decision.org_id == self.org_id, Decision.evaluation_id == evaluation_id
            )
            .order_by(Decision.created_at)
        )
        return list(result.scalars())


# ─── API keys (ADR 0015) ──────────────────────────────────────────────────────


class ApiKeyRepository(_TenantRepository):
    """Add, list, revoke. There is no delete: a revoked key stays on record."""

    def add(self, key: ApiKey) -> ApiKey:
        return self._own(key)

    async def list(self) -> list[ApiKey]:
        result = await self.session.execute(
            select(ApiKey)
            .where(ApiKey.org_id == self.org_id)
            .order_by(desc(ApiKey.created_at))
        )
        return list(result.scalars())

    async def get(self, key_id: str) -> ApiKey | None:
        key_id_ = _canonical_uuid(key_id)
        if key_id_ is None:
            return None
        result = await self.session.execute(
            select(ApiKey).where(ApiKey.org_id == self.org_id, ApiKey.id == key_id_)
        )
        return result.scalar_one_or_none()


@dataclass(frozen=True)
class UsableKey:
    id: str
    org_id: str
    permissions: list[str]


# last_used_at is written at most this often per key (also in migration 0007)
KEY_USE_RECORD_INTERVAL = timedelta(minutes=1)


async def use_api_key(session: AsyncSession, key_hash: str) -> UsableKey | None:
    """
    The key with this hash, if it exists and isn't revoked, in any org; and
    record that it was used. Like the invite lookup, it runs before the org
    is known, so on Postgres it goes through a SECURITY DEFINER function
    (migration 0007) that returns only the id, org and permissions.
    """
    if _is_postgres(session):
        result = await session.execute(
            text("SELECT id, org_id, permissions FROM vendoriq_use_api_key(:h)"),
            {"h": key_hash},
        )
        row = result.one_or_none()
        if row is None:
            return None
        return UsableKey(str(row.id), str(row.org_id), list(row.permissions))

    now = datetime.now(UTC)
    key = (
        await session.execute(
            select(ApiKey).where(
                ApiKey.key_hash == key_hash, ApiKey.revoked_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if key is None:
        return None
    last = key.last_used_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)  # SQLite drops the zone
    if last is None or now - last >= KEY_USE_RECORD_INTERVAL:
        key.last_used_at = now
    return UsableKey(key.id, key.org_id, list(key.permissions))


# ─── Audit log (ADR 0016) ─────────────────────────────────────────────────────


class AuditRepository(_TenantRepository):
    """
    Append and read this org's audit chain. There is no update or delete.

    record() is called in the same transaction as the action it records.
    On Postgres it first takes a transaction-scoped advisory lock for the
    org, so two requests appending at once take turns: each reads the last
    event, then adds the next, and the chain never forks. The org's
    AuditChainHead backs that up (ADR 0051): it moves from seq n to n + 1
    only if it is still at n, so of two appends of the same seq only one
    can commit.
    """

    async def record(
        self,
        *,
        actor: str,
        action: str,
        target_type: str | None = None,
        target_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditEvent:
        from app.services import audit  # plain functions; no import cycle

        if action not in audit.ACTIONS:
            raise ValueError(f"unknown audit action: {action}")
        if _is_postgres(self.session):
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"vendoriq.audit:{self.org_id}"},
            )
        head = (
            await self.session.execute(
                select(AuditChainHead.seq, AuditChainHead.hash).where(
                    AuditChainHead.org_id == self.org_id
                )
            )
        ).one_or_none()
        # No head yet: the org's first event, or events written before heads
        # were kept (a database made without migration 0013's backfill)
        last = (
            head
            or (
                await self.session.execute(
                    select(AuditEvent.seq, AuditEvent.hash)
                    .where(AuditEvent.org_id == self.org_id)
                    .order_by(desc(AuditEvent.seq))
                    .limit(1)
                )
            ).one_or_none()
        )
        seq, prev_hash = (last.seq + 1, last.hash) if last else (1, audit.GENESIS)
        # Microseconds kept as Postgres stores them, so the hash re-checks
        created_at = datetime.now(UTC)
        details = details or {}
        event = AuditEvent(
            seq=seq,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=details,
            created_at=created_at,
            prev_hash=prev_hash,
        )
        event.org_id = self.org_id
        event.hash = audit.chain_hash(
            prev_hash,
            audit.payload(
                org_id=self.org_id,
                seq=seq,
                actor=actor,
                action=action,
                target_type=target_type,
                target_id=target_id,
                details=details,
                created_at=created_at,
            ),
        )
        self.session.add(event)
        if head is None:
            # A second first head for this org fails on its primary key
            self.session.add(
                AuditChainHead(org_id=self.org_id, seq=seq, hash=event.hash)
            )
        else:
            moved = await self.session.execute(
                update(AuditChainHead)
                .where(
                    AuditChainHead.org_id == self.org_id, AuditChainHead.seq == seq - 1
                )
                .values(seq=seq, hash=event.hash)
                .execution_options(synchronize_session=False)
            )
            if getattr(moved, "rowcount", 0) != 1:
                raise RuntimeError("the audit chain moved while this event was added")
        await self.session.flush()
        return event

    async def newest_first(
        self, limit: int = 100, before_seq: int | None = None
    ) -> list[AuditEvent]:
        query = select(AuditEvent).where(AuditEvent.org_id == self.org_id)
        if before_seq is not None:
            query = query.where(AuditEvent.seq < before_seq)
        result = await self.session.execute(
            query.order_by(desc(AuditEvent.seq)).limit(limit)
        )
        return list(result.scalars())

    async def chain(self) -> list[AuditEvent]:
        """Every event of this org, in order, for verification."""
        result = await self.session.execute(
            select(AuditEvent)
            .where(AuditEvent.org_id == self.org_id)
            .order_by(AuditEvent.seq)
        )
        return list(result.scalars())


async def orgs_with_audit_events(session: AsyncSession) -> list[str]:
    """
    Every org that has an audit chain, for the nightly check. On Postgres
    through a SECURITY DEFINER function (migration 0008) that returns org
    ids only; the check then reads each chain inside that org.
    """
    if _is_postgres(session):
        result = await session.execute(text("SELECT org_id FROM vendoriq_audit_orgs()"))
    else:
        result = await session.execute(select(AuditEvent.org_id).distinct())
    return sorted(str(org) for org in result.scalars())


# ─── Engagements and documents ────────────────────────────────────────────────


class EngagementRepository(_TenantRepository):
    def add(self, engagement: VendorEngagement) -> VendorEngagement:
        return self._own(engagement)

    async def get(self, engagement_id: str) -> VendorEngagement | None:
        engagement_id_ = _canonical_uuid(engagement_id)
        if engagement_id_ is None:
            return None
        result = await self.session.execute(
            select(VendorEngagement).where(
                VendorEngagement.org_id == self.org_id,
                VendorEngagement.id == engagement_id_,
            )
        )
        return result.scalar_one_or_none()

    async def newest_first(self) -> Sequence[VendorEngagement]:
        result = await self.session.execute(
            select(VendorEngagement)
            .where(VendorEngagement.org_id == self.org_id)
            .order_by(VendorEngagement.created_at.desc())
        )
        return result.scalars().all()


class DocumentRepository(_TenantRepository):
    def _select(self) -> Select[VendorDocument]:
        return select(VendorDocument).where(VendorDocument.org_id == self.org_id)

    def add(self, document: VendorDocument) -> VendorDocument:
        return self._own(document)

    async def get(self, document_id: str) -> VendorDocument | None:
        document_id_ = _canonical_uuid(document_id)
        if document_id_ is None:
            return None
        result = await self.session.execute(
            self._select().where(VendorDocument.id == document_id_)
        )
        return result.scalar_one_or_none()

    async def for_engagement(self, engagement_id: str) -> list[VendorDocument]:
        result = await self.session.execute(
            self._select()
            .where(VendorDocument.engagement_id == engagement_id)
            .order_by(VendorDocument.created_at)
        )
        return list(result.scalars())

    async def all_oldest_first(self) -> list[VendorDocument]:
        result = await self.session.execute(
            self._select().order_by(VendorDocument.created_at)
        )
        return list(result.scalars())

    async def find_duplicate(
        self, engagement_id: str, sha256: str
    ) -> VendorDocument | None:
        result = await self.session.execute(
            self._select().where(
                VendorDocument.engagement_id == engagement_id,
                VendorDocument.sha256 == sha256,
            )
        )
        return result.scalars().first()

    async def claim_failed_for_reparse(self, document_id: str) -> bool:
        """
        Move a failed document back to pending. The WHERE on the status makes
        two retries at the same moment claim it once, not twice.
        """
        result = await self.session.execute(
            update(VendorDocument)
            .where(
                VendorDocument.org_id == self.org_id,
                VendorDocument.id == document_id,
                VendorDocument.parse_status == "failed",
            )
            .values(parse_status="pending", parse_error=None)
        )
        return bool(getattr(result, "rowcount", 0))


class ContactRepository(_TenantRepository):
    """Vendor contacts (ADR 0052): who may answer for which engagement."""

    def add(self, contact: EngagementContact) -> EngagementContact:
        return self._own(contact)

    async def for_engagement(self, engagement_id: str) -> list[EngagementContact]:
        result = await self.session.execute(
            select(EngagementContact)
            .where(
                EngagementContact.org_id == self.org_id,
                EngagementContact.engagement_id == engagement_id,
            )
            .order_by(EngagementContact.created_at)
        )
        return list(result.scalars())

    async def get(self, contact_id: str) -> EngagementContact | None:
        contact_id_ = _canonical_uuid(contact_id)
        if contact_id_ is None:
            return None
        result = await self.session.execute(
            select(EngagementContact).where(
                EngagementContact.org_id == self.org_id,
                EngagementContact.id == contact_id_,
            )
        )
        return result.scalar_one_or_none()

    async def active_for_user(self, keycloak_user_id: str) -> EngagementContact | None:
        """This org's active row for the user, if any."""
        result = await self.session.execute(
            select(EngagementContact).where(
                EngagementContact.org_id == self.org_id,
                EngagementContact.keycloak_user_id == keycloak_user_id,
                EngagementContact.status == "active",
            )
        )
        return result.scalar_one_or_none()


class AnswerRepository(_TenantRepository):
    """One engagement's questionnaire answers (ADR 0052)."""

    def add(self, answer: QuestionnaireAnswer) -> QuestionnaireAnswer:
        return self._own(answer)

    async def for_engagement(
        self, engagement_id: str
    ) -> dict[str, QuestionnaireAnswer]:
        result = await self.session.execute(
            select(QuestionnaireAnswer).where(
                QuestionnaireAnswer.org_id == self.org_id,
                QuestionnaireAnswer.engagement_id == engagement_id,
            )
        )
        return {a.question_id: a for a in result.scalars()}


async def find_contact_by_user(
    session: AsyncSession, keycloak_user_id: str
) -> EngagementContact | None:
    """
    A signed-in vendor contact's active engagement, in any org: the other
    cross-org read, beside the invite lookup. The token's sub names at most
    one active row (uq_engagement_contacts_active_user), whose org the
    caller then enters. On Postgres it goes through a SECURITY DEFINER
    function (migration 0014) that matches on the user id alone.
    """
    if _is_postgres(session):
        statement: Any = select(EngagementContact).from_statement(
            text("SELECT * FROM vendoriq_engagement_for_contact(:user_id)")
        )
    else:
        statement = select(EngagementContact).where(
            EngagementContact.keycloak_user_id == keycloak_user_id,
            EngagementContact.status == "active",
        )
    result = await session.execute(statement, {"user_id": keycloak_user_id})
    return result.scalar_one_or_none()


async def find_engagement_by_invite(
    session: AsyncSession, token_hash: str
) -> VendorEngagement | None:
    """
    The engagement an invite token opens, in any org. The only cross-org
    read a request makes: the portal has no sign-in, and the token's hash is
    unique, so it names one engagement, whose org the caller then enters
    (tenant.enter_org). On Postgres row-level security hides every org's
    rows until then, so the lookup goes through a narrow SECURITY DEFINER
    function (migration 0005, ADR 0012) that matches on the hash alone.
    """
    if _is_postgres(session):
        statement: Any = select(VendorEngagement).from_statement(
            text("SELECT * FROM vendoriq_engagement_for_invite(:token_hash)")
        )
    else:
        statement = select(VendorEngagement).where(
            VendorEngagement.invite_token_hash == token_hash
        )
    result = await session.execute(statement, {"token_hash": token_hash})
    return result.scalar_one_or_none()


# ─── Shared public data ───────────────────────────────────────────────────────


class CertCacheRepository:
    """Public certification lookups, shared by every org (ADR 0010)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, vendor_key: str) -> CertCache | None:
        result = await self.session.execute(
            select(CertCache).where(CertCache.vendor_name == vendor_key)
        )
        return result.scalar_one_or_none()

    def add(self, row: CertCache) -> CertCache:
        self.session.add(row)
        return row


class CompanyRepository:
    """
    The company directory (ADR 0023): public reference data, shared by every
    org. The app only reads it; replace_all is for the refresh, which runs
    as the database owner.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def latest_refresh(self) -> datetime | None:
        return (
            await self.session.execute(select(func.max(Company.refreshed_at)))
        ).scalar()

    async def count(self) -> int:
        return (
            await self.session.execute(select(func.count()).select_from(Company))
        ).scalar_one()

    async def all(self) -> Sequence[Company]:
        return (await self.session.execute(select(Company))).scalars().all()

    async def replace_all(self, rows: list[Company]) -> None:
        """Every row replaced, in the caller's transaction: commit it once."""
        await self.session.execute(delete(Company))
        self.session.add_all(rows)


# ─── Maintenance (every org) ──────────────────────────────────────────────────


class MaintenanceRepository:
    """
    Work the server does for itself, across every org: today, recovering
    parses the last process left behind. Never used from a request.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def unfinished_documents(self) -> list[tuple[str, str, str]]:
        """(id, org_id, parse_status) of every pending or parsing document."""
        if _is_postgres(self.session):
            # Row-level security: through the SECURITY DEFINER function (ADR 0012)
            result = await self.session.execute(
                text(
                    "SELECT id, org_id, parse_status FROM vendoriq_unfinished_documents()"
                )
            )
        else:
            result = await self.session.execute(
                select(
                    VendorDocument.id,
                    VendorDocument.org_id,
                    VendorDocument.parse_status,
                ).where(VendorDocument.parse_status.in_(("pending", "parsing")))
            )
        return [(str(i), str(o), s) for i, o, s in result.all()]

    async def fail_interrupted(self, document_ids: list[str], error: str) -> None:
        if _is_postgres(self.session):
            await self.session.execute(
                text("SELECT vendoriq_fail_interrupted(CAST(:ids AS uuid[]), :error)"),
                {"ids": document_ids, "error": error},
            )
            return
        await self.session.execute(
            update(VendorDocument)
            .where(
                VendorDocument.id.in_(document_ids),
                VendorDocument.parse_status == "parsing",
            )
            .values(parse_status="failed", parse_error=error, evidence_tier=None)
        )


async def ping(session: AsyncSession) -> None:
    """A round trip to the database (the health check)."""
    await session.execute(text("SELECT 1"))
