# backend/app/db/models.py

"""
Database Models
===============

Tables:
    evaluations  — the final results of each vendor evaluation (tenant-owned)
    cert_cache   — cached certification discovery results (7-day TTL; shared,
                   public data only)
    jobs         — async job tracking for the 2-minute evaluation pipeline
                   (tenant-owned)

    decisions    — approve / reject on an evaluation, append-only (ADR 0014,
                   tenant-owned)

    Vendor document onboarding (ADR 0005), tenant-owned (org_id NOT NULL):
    vendor_engagements     — a client's invite to one vendor
    vendor_documents       — files the vendor uploaded for an engagement
    questionnaire_answers  — security questionnaire answers for an engagement

WHY A JOBS TABLE?
    The evaluation pipeline takes ~2 minutes. HTTP connections time out.
    The async job pattern solves this:
        POST /evaluate   → creates a job record, starts background task, returns job_id (202)
        GET /jobs/{id}   → polls status (pending → running → complete/failed)

    The job table is the contract between the API and the background worker.
    Even if the server restarts mid-evaluation, the job status is in PostgreSQL.
    The client can resume polling when the server comes back up.
"""

import uuid
from typing import Any
from datetime import UTC, datetime, timezone
from sqlalchemy import (
    JSON, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, Uuid, text,
)
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.db.database import Base


# ─── Evaluation Model ─────────────────────────────────────────────────────────

class Evaluation(Base):
    __tablename__ = "evaluations"
    __table_args__ = (
        Index("ix_evaluations_org_id_created_at", "org_id", "created_at"),
    )

    # Primary key — random UUID so it's globally unique
    id: Mapped[str] = mapped_column(
        String, primary_key=True,
        default=lambda: str(uuid.uuid4())
    )

    # The org that ran it: from the caller's verified token, never a request body
    org_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)

    # The user who started it (their token's sub). Separation of duties
    # (ADR 0014): they can never decide on it. NULL on rows from before it
    # was recorded; those can't be decided on.
    run_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Who was evaluated and by whom
    vendor_name:   Mapped[str] = mapped_column(String(255), index=True)
    company_name:  Mapped[str] = mapped_column(String(255), index=True)
    evaluation_id: Mapped[str] = mapped_column(String(255), unique=True)

    # The 5 agent scores
    financial_score:   Mapped[float | None] = mapped_column(Float, nullable=True)
    compliance_score:  Mapped[float | None] = mapped_column(Float, nullable=True)
    operational_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    reputation_score:  Mapped[float | None] = mapped_column(Float, nullable=True)
    strategic_score:   Mapped[float | None] = mapped_column(Float, nullable=True)

    # Meta-agent outputs
    composite_score:   Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_score:        Mapped[float | None] = mapped_column(Float, nullable=True)
    fit_score:         Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence:        Mapped[float | None] = mapped_column(Float, nullable=True)
    recommendation:    Mapped[str | None]   = mapped_column(String(50), nullable=True)

    # Full explanation text for the CPO
    final_explanation: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Store all red flags as a JSON array
    red_flags: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # The weights used for this evaluation
    weights:       Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # JSONB on Postgres, matching the production Supabase column (changed
    # there by hand at some point); plain JSON elsewhere, e.g. SQLite tests.
    agent_outputs: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    # Where agent_outputs is kept instead, in object storage (ADR 0051,
    # app/services/blobs.py). NULL on rows from before; those keep the column.
    agent_outputs_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Which company was evaluated (ADR 0024): VendorIdentity.as_dict().
    # None for evaluations from before the company directory.
    vendor_identity: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # What produced the scores (ADR 0029): the agents' prompt versions as one
    # sha256 (pipeline.PROMPT_HASH), and the models they ran on, sorted and
    # comma-separated. NULL for evaluations from before they were recorded.
    prompt_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_id:    Mapped[str | None] = mapped_column(String(255), nullable=True)

    # When it ran
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self) -> dict:
        """Lightweight summary — used by list_evaluations."""
        return {
            "id":            self.id,
            "vendor_name":   self.vendor_name,
            "company_name":  self.company_name,
            "evaluation_id": self.evaluation_id,
            "scores": {
                "financial":   self.financial_score,
                "compliance":  self.compliance_score,
                "operational": self.operational_score,
                "reputation":  self.reputation_score,
                "strategic":   self.strategic_score,
                "composite":   self.composite_score,
                "risk":        self.risk_score,
                "fit":         self.fit_score,
            },
            "confidence":     self.confidence,
            "recommendation": self.recommendation,
            "red_flags":      self.red_flags,
            "vendor_identity": self.vendor_identity,
            "prompt_hash":    self.prompt_hash,
            "model_id":       self.model_id,
            "created_at":     self.created_at.isoformat(),
        }


# ─── CertCache Model ──────────────────────────────────────────────────────────

class CertCache(Base):
    """
    Persistent cert cache in PostgreSQL.
    Redis is the L1 fast cache. This is the L2 persistent backup.

    If Redis restarts, the next read misses Redis but hits Supabase here.
    Both caches are always written together.
    """
    __tablename__ = "cert_cache"

    vendor_name: Mapped[str] = mapped_column(
        String(255), primary_key=True
    )
    certifications_found:            Mapped[list | None] = mapped_column(JSON, nullable=True)
    certification_evidence_tiers:    Mapped[dict | None] = mapped_column(JSON, nullable=True)
    regulatory_frameworks_disclosed: Mapped[list | None] = mapped_column(JSON, nullable=True)
    evidence:                        Mapped[list | None] = mapped_column(JSON, nullable=True)
    sources_checked:                 Mapped[list | None] = mapped_column(JSON, nullable=True)
    edgar_cik:                       Mapped[str | None]  = mapped_column(String(50), nullable=True)
    cached_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ─── Job Model — NEW ──────────────────────────────────────────────────────────

class Job(Base):
    """
    Async job tracking for the 2-minute vendor evaluation pipeline.

    The job lifecycle:
        pending  → The job was created but the background task hasn't started yet
        running  → The pipeline is actively running
        complete → Pipeline finished, result is in the result column
        failed   → Pipeline threw an exception, error is in the error column

    The progress field (0-100) lets the frontend show a real progress bar
    instead of a fake timer-based animation.

    The current_step field shows exactly what the pipeline is doing right now,
    which maps to the loading steps displayed in the React frontend.
    """
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_org_id_created_at", "org_id", "created_at"),
    )

    # Primary key. New ids are random UUIDs (unguessable); older rows keep
    # their "job-<12 hex>" ids, so the column stays a string.
    job_id: Mapped[str] = mapped_column(
        String(50), primary_key=True
    )

    # The org that started it: from the caller's verified token
    org_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)

    # The user who started it (their token's sub), handed to the evaluation
    run_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # What is being evaluated
    vendor_name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Job lifecycle
    status: Mapped[str] = mapped_column(
        String(20),
        default="pending",
        # Allowed values: pending, running, complete, failed
    )

    # Human-readable step label for the frontend loading animation
    # Examples: "Scraping financial data", "Running compliance agent", "Done"
    current_step: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Progress percentage (0-100) for the frontend progress bar
    progress: Mapped[int] = mapped_column(Integer, default=0)

    # The full evaluation result JSON (only populated when status == complete)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Where that result is kept instead, in object storage (ADR 0051); NULL
    # on jobs from before, which keep the column
    result_key: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Error message if the pipeline failed (only populated when status == failed)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Timestamps for monitoring and debugging
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def to_status_dict(self) -> dict:
        """
        What the GET /jobs/{job_id} endpoint returns while the job is running.
        Lightweight — no result yet.
        """
        return {
            "job_id":       self.job_id,
            "vendor_name":  self.vendor_name,
            "status":       self.status,
            "current_step": self.current_step,
            "progress":     self.progress,
            "created_at":   self.created_at.isoformat(),
            "updated_at":   self.updated_at.isoformat(),
        }

    def to_complete_dict(self, result: dict | None) -> dict:
        """
        What the GET /jobs/{job_id} endpoint returns when status == complete.
        Includes the full evaluation result (blobs.column_or_blob reads it).
        """
        d = self.to_status_dict()
        d["result"] = result
        return d


# ─── Vendor document onboarding (ADR 0005) ────────────────────────────────────
#
# Every row carries org_id NOT NULL, from the caller's verified token
# (app/auth.py) or, for portal uploads, from the engagement the invite
# opens; never from a request body. Ids are UUIDs (native uuid on Postgres) so
# Phase 1's row-level security can compare org_id to a uuid directly.

ENGAGEMENT_STATUSES = ("invited", "submitted", "closed")
DOCUMENT_KINDS = ("soc2", "iso27001", "other", "unknown")
PARSE_STATUSES = ("pending", "parsing", "parsed", "failed")
# suggested: autofill, from a document; answered: the vendor's own;
# accepted / edited: the client's review of either (ADR 0052)
ANSWER_STATUSES = ("suggested", "answered", "accepted", "edited", "unanswered")
CONTACT_STATUSES = ("active", "revoked")

# JSONB on Postgres, plain JSON elsewhere (SQLite tests), like agent_outputs
JSON_DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


def _uuid_str() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class VendorEngagement(Base):
    """
    A client company inviting one vendor to upload documents. The vendor
    reaches it only through the invite link; the token itself is never
    stored, only its SHA-256 hash, and it stops working at invite_expires_at.
    """
    __tablename__ = "vendor_engagements"
    __table_args__ = (
        CheckConstraint(_one_of("status", ENGAGEMENT_STATUSES), name="ck_vendor_engagements_status"),
        Index("ix_vendor_engagements_org_id_created_at", "org_id", "created_at"),
    )

    id:                Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:            Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    vendor_name:       Mapped[str] = mapped_column(String(255), nullable=False)
    company_name:      Mapped[str] = mapped_column(String(255), nullable=False)   # the client
    invite_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    invite_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status:            Mapped[str] = mapped_column(String(20), nullable=False, default="invited")
    created_at:        Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class VendorDocument(Base):
    """
    One uploaded file. storage_key is a path relative to the document storage
    directory (MinIO from Phase 4); parse results land in extracted.
    """
    __tablename__ = "vendor_documents"
    __table_args__ = (
        CheckConstraint(_one_of("kind", DOCUMENT_KINDS), name="ck_vendor_documents_kind"),
        CheckConstraint(_one_of("parse_status", PARSE_STATUSES), name="ck_vendor_documents_parse_status"),
        Index("ix_vendor_documents_org_id_created_at", "org_id", "created_at"),
        Index("ix_vendor_documents_engagement_id", "engagement_id"),
        # One row per file per engagement, so a duplicate upload race can't
        # store the same file twice (migration 0003)
        UniqueConstraint("engagement_id", "sha256", name="uq_vendor_documents_engagement_sha256"),
    )

    id:            Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:        Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    engagement_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("vendor_engagements.id", ondelete="CASCADE"), nullable=False
    )
    kind:          Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    filename:      Mapped[str] = mapped_column(String(255), nullable=False)
    content_type:  Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes:    Mapped[int] = mapped_column(Integer, nullable=False)
    sha256:        Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key:   Mapped[str] = mapped_column(String(512), nullable=False)
    parse_status:  Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    parse_error:   Mapped[str | None] = mapped_column(Text, nullable=True)
    extracted:     Mapped[dict | None] = mapped_column(JSON_DOCUMENT, nullable=True)
    evidence_tier: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # An analyst's check of an ISO certificate on the public register
    # (ADR 0052): who, when, where, what they saw. Set: VERIFIED_REGISTRY.
    registry_check: Mapped[dict | None] = mapped_column(JSON_DOCUMENT, nullable=True)
    created_at:    Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class EngagementContact(Base):
    """
    A vendor contact (ADR 0052): a Keycloak user with the vendor_contact
    role, who may answer for this one engagement. At most one active row
    per user, so a contact is limited to one vendor relationship; revoking
    keeps the row, for the record.
    """
    __tablename__ = "engagement_contacts"
    __table_args__ = (
        CheckConstraint(_one_of("status", CONTACT_STATUSES), name="ck_engagement_contacts_status"),
        Index("ix_engagement_contacts_org_id_created_at", "org_id", "created_at"),
        Index("ix_engagement_contacts_engagement_id", "engagement_id"),
        Index(
            "uq_engagement_contacts_active_user", "keycloak_user_id", unique=True,
            postgresql_where=text("status = 'active'"), sqlite_where=text("status = 'active'"),
        ),
    )

    id:               Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:           Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    engagement_id:    Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("vendor_engagements.id", ondelete="CASCADE"), nullable=False
    )
    keycloak_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    email:            Mapped[str] = mapped_column(String(320), nullable=False)
    status:           Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    invited_by:       Mapped[str] = mapped_column(String(255), nullable=False)
    created_at:       Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    revoked_at:       Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class QuestionnaireAnswer(Base):
    """
    One answer per (engagement, question). Autofill writes "suggested" rows
    with their source document, page and quote; the client's accepted or
    edited answers are kept when autofill runs again.
    """
    __tablename__ = "questionnaire_answers"
    __table_args__ = (
        CheckConstraint(_one_of("status", ANSWER_STATUSES), name="ck_questionnaire_answers_status"),
        UniqueConstraint("engagement_id", "question_id", name="uq_questionnaire_answers_engagement_question"),
        Index("ix_questionnaire_answers_org_id_created_at", "org_id", "created_at"),
    )

    id:                 Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:             Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    engagement_id:      Mapped[str] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("vendor_engagements.id", ondelete="CASCADE"), nullable=False
    )
    question_id:        Mapped[str] = mapped_column(String(100), nullable=False)
    value:              Mapped[dict | list | str | bool | None] = mapped_column(JSON_DOCUMENT, nullable=True)
    source_document_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False), ForeignKey("vendor_documents.id", ondelete="SET NULL"), nullable=True
    )
    source_page:        Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_quote:       Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence:         Mapped[float | None] = mapped_column(Float, nullable=True)
    status:             Mapped[str] = mapped_column(String(20), nullable=False, default="unanswered")
    reviewed_by:        Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at:        Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at:         Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    updated_at:         Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )


# ─── Decisions (ADR 0014) ─────────────────────────────────────────────────────

DECISIONS = ("approve", "reject")


class Decision(Base):
    """
    One approver's decision on one evaluation. Append-only: the app's
    database role may insert and read, never update or delete (migration
    0006), so a decision once recorded stays as it was.

    The rules (app/services/decisions.py): the user who ran the evaluation
    can't decide on it; approving over an AI REJECT needs two different
    approvers; once the outcome is reached, no more decisions.
    """
    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint(_one_of("decision", DECISIONS), name="ck_decisions_decision"),
        # One decision per approver per evaluation: nobody counts twice
        UniqueConstraint("evaluation_id", "decided_by", name="uq_decisions_evaluation_decided_by"),
        Index("ix_decisions_org_id_created_at", "org_id", "created_at"),
    )

    id:              Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:          Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    evaluation_id:   Mapped[str] = mapped_column(
        String(255), ForeignKey("evaluations.evaluation_id", ondelete="RESTRICT"), nullable=False
    )
    decided_by:      Mapped[str] = mapped_column(String(255), nullable=False)   # token sub
    decided_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)  # display only
    decision:        Mapped[str] = mapped_column(String(10), nullable=False)
    # Required when approving over an AI REJECT
    reason:          Mapped[str | None] = mapped_column(Text, nullable=True)
    # The AI's recommendation at the time, kept with the decision
    ai_recommendation: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at:      Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


# ─── API keys (Phase 1 item 10, ADR 0015) ─────────────────────────────────────

# What a key may be given: reading and running, never deciding or managing.
# A decision needs a person who signed in recently (ADR 0014).
API_KEY_PERMISSIONS = ("can_view", "can_run")


class ApiKey(Base):
    """
    A key for an integration, scoped to one org and a set of permissions.

    Only a SHA-256 of the key is stored; the key itself is shown once, when
    created. `prefix` (the key's first characters) is kept to tell keys
    apart in a list. A revoked key stays, so its history is kept.
    """
    __tablename__ = "api_keys"
    __table_args__ = (
        UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
        Index("ix_api_keys_org_id_created_at", "org_id", "created_at"),
    )

    id:           Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:       Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    name:         Mapped[str] = mapped_column(String(100), nullable=False)
    prefix:       Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash:     Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 hex
    permissions:  Mapped[list] = mapped_column(JSON, nullable=False)
    created_by:   Mapped[str] = mapped_column(String(255), nullable=False)  # token sub
    created_at:   Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at:   Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by:   Mapped[str | None] = mapped_column(String(255), nullable=True)


# ─── Audit log (Phase 1 item 11, ADR 0016) ────────────────────────────────────


class AuditEvent(Base):
    """
    One entry in an org's tamper-evident audit log.

    Each org's events form a hash chain: `seq` counts 1, 2, 3… and
    `hash = sha256(prev_hash + payload)`, where payload is every other field
    in a fixed JSON form (app/services/audit.py). Editing, removing or
    reordering a row breaks every hash after it. The app's database role may
    insert and read, never update or delete (migration 0008).

    On Postgres the table is partitioned by month of created_at (ADR 0051),
    so its primary key there is (id, created_at) and no constraint can span
    the partitions: AuditChainHead, not a unique (org_id, seq), keeps each
    chain free of gaps and forks.
    """
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_org_id_seq", "org_id", "seq"),
        Index("ix_audit_events_org_id_created_at", "org_id", "created_at"),
    )

    id:          Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=_uuid_str)
    org_id:      Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    seq:         Mapped[int] = mapped_column(Integer, nullable=False)
    actor:       Mapped[str] = mapped_column(String(255), nullable=False)  # token sub or api_key:<id>
    action:      Mapped[str] = mapped_column(String(64), nullable=False)   # e.g. decision.recorded
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id:   Mapped[str | None] = mapped_column(String(255), nullable=True)
    details:     Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at:  Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    prev_hash:   Mapped[str] = mapped_column(String(64), nullable=False)   # 64 zeros for seq 1
    hash:        Mapped[str] = mapped_column(String(64), nullable=False)


class AuditChainHead(Base):
    """
    The last event of an org's audit chain (ADR 0051). Appending moves it
    from seq n to n + 1 only if it is still at n, in the same transaction
    as the event: two appends of the same seq can't both commit, whichever
    partitions their events went to. One row per org; the app may insert
    and update it, never delete it.
    """
    __tablename__ = "audit_chain_heads"

    org_id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    seq:    Mapped[int] = mapped_column(Integer, nullable=False)
    hash:   Mapped[str] = mapped_column(String(64), nullable=False)


class Company(Base):
    """
    One company in the directory (ADR 0023): public reference data from
    Wikidata and the SEC, shared by every org and holding nothing of any
    org's. Written only by the refresh command (scripts/refresh_companies.py,
    as the database owner); the app may only read it.
    """
    __tablename__ = "companies"
    __table_args__ = (
        Index("ix_companies_cik", "cik"),
        Index("ix_companies_lei", "lei"),
    )

    company_id:   Mapped[str] = mapped_column(String(64), primary_key=True)   # "wd:Q37156", "sec:0000051143"
    name:         Mapped[str] = mapped_column(String(512), nullable=False)
    names:        Mapped[list] = mapped_column(JSON, nullable=False)          # every known name, name first
    country:      Mapped[str | None] = mapped_column(String(2), nullable=True)   # ISO 3166-1 alpha-2
    cik:          Mapped[str | None] = mapped_column(String(10), nullable=True)
    lei:          Mapped[str | None] = mapped_column(String(20), nullable=True)
    websites:     Mapped[list] = mapped_column(JSON, nullable=False)
    listings:     Mapped[list] = mapped_column(JSON, nullable=False)          # [{ticker, exchange_id, exchange, mic, yahoo_symbol}]
    sources:      Mapped[list] = mapped_column(JSON, nullable=False)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ─── RAG store (ADR 0050) ─────────────────────────────────────────────────────
# pgvector on Postgres: 384 numbers from app/services/embeddings.py, unit
# length, searched by cosine distance (<=>) through an HNSW index. SQLite
# (tests) keeps the numbers as a JSON list; app/services/vector_store.py
# then ranks them itself, exactly.
EMBEDDING = Vector(384).with_variant(JSON(), "sqlite")
# The approximate-nearest-neighbour index, for cosine distance (<=>);
# ignored on SQLite, which gets a plain index
HNSW_COSINE: dict[str, Any] = {"postgresql_using": "hnsw", "postgresql_ops": {"embedding": "vector_cosine_ops"}}


class KnowledgeChunk(Base):
    """
    Shared reference text (knowledge_base.BENCHMARK_DOCS, COMPLIANCE_DOCS):
    public guidance only, no org's data, so no org_id. Written only by
    scripts/seed_knowledge.py as the database owner; the app may only read.
    """
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index("ix_knowledge_chunks_collection", "collection"),
        Index("ix_knowledge_chunks_embedding", "embedding", **HNSW_COSINE),
    )

    id:         Mapped[str] = mapped_column(String(100), primary_key=True)
    collection: Mapped[str] = mapped_column(String(50), nullable=False)
    document:   Mapped[str] = mapped_column(Text, nullable=False)
    meta:       Mapped[dict] = mapped_column("metadata", JSON_DOCUMENT, nullable=False)
    embedding:  Mapped[list] = mapped_column(EMBEDDING, nullable=False)


class EvaluationEmbedding(Base):
    """
    A completed evaluation as RAG context for its own org's later
    evaluations of other vendors (knowledge_base.evaluation_entry).
    Tenant-owned: row-level security on org_id, like every other such table.
    """
    __tablename__ = "evaluation_embeddings"
    __table_args__ = (
        Index("ix_evaluation_embeddings_org_id_created_at", "org_id", "created_at"),
        Index("ix_evaluation_embeddings_embedding", "embedding", **HNSW_COSINE),
    )

    id:          Mapped[str] = mapped_column(String(255), primary_key=True)   # the evaluation_id
    org_id:      Mapped[str] = mapped_column(Uuid(as_uuid=False), nullable=False)
    vendor_name: Mapped[str] = mapped_column(String(255), nullable=False)
    document:    Mapped[str] = mapped_column(Text, nullable=False)
    meta:        Mapped[dict] = mapped_column("metadata", JSON_DOCUMENT, nullable=False)
    embedding:   Mapped[list] = mapped_column(EMBEDDING, nullable=False)
    created_at:  Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
