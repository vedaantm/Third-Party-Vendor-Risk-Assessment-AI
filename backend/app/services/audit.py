# backend/app/services/audit.py
"""
Tamper-evident audit log (Phase 1 item 11, ADR 0016)
====================================================

Each org's events form a hash chain:

    event 1:  prev_hash = 000…0 (64 zeros)   hash = sha256(prev_hash + payload_1)
    event 2:  prev_hash = hash of event 1     hash = sha256(prev_hash + payload_2)
    …

`payload` is every other field of the event in one fixed JSON form
(sorted keys, no spaces, UTC timestamps to the microsecond), so the same
event always hashes the same. Change any field of any event, remove one or
swap two, and its hash no longer matches, nor does any after it.

The app's database role can only add and read events (migration 0008).
The chain is for what that can't stop: someone with the database owner's
password editing rows directly. verify() finds it; the nightly
scripts/verify_audit_chain.py runs it over every org.

This module is plain functions; the repository (AuditRepository) writes
events in the same transaction as the action they record, so an action
and its audit entry commit together or not at all.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

GENESIS = "0" * 64

# What gets recorded. A new action goes here, so the list stays one place.
ACTIONS = frozenset(
    {
        "evaluation.requested",
        "decision.recorded",
        "api_key.created",
        "api_key.revoked",
        "engagement.created",
        "engagement.invite_reissued",
        "document.uploaded",
        # The vendor portal (ADR 0052)
        "document.malware_detected",
        "document.registry_checked",
        "engagement.contact_invited",
        "engagement.contact_revoked",
        "questionnaire.answered",
        "questionnaire.autofilled",
        "questionnaire.answer_accepted",
        "questionnaire.answer_edited",
    }
)


class _Event(Protocol):
    org_id: str
    seq: int
    actor: str
    action: str
    target_type: str | None
    target_id: str | None
    details: dict[str, Any]
    created_at: datetime
    prev_hash: str
    hash: str


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)  # SQLite returns naive UTC
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def payload(
    *,
    org_id: str,
    seq: int,
    actor: str,
    action: str,
    target_type: str | None,
    target_id: str | None,
    details: dict[str, Any],
    created_at: datetime,
) -> str:
    """The event's fields in the one form that gets hashed."""
    return json.dumps(
        {
            "org_id": str(org_id),
            "seq": seq,
            "actor": actor,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "details": details,
            "created_at": _timestamp(created_at),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def chain_hash(prev_hash: str, event_payload: str) -> str:
    return hashlib.sha256((prev_hash + event_payload).encode()).hexdigest()


def hash_of(event: _Event) -> str:
    """What the event's hash should be, from its fields and prev_hash."""
    return chain_hash(
        event.prev_hash,
        payload(
            org_id=event.org_id,
            seq=event.seq,
            actor=event.actor,
            action=event.action,
            target_type=event.target_type,
            target_id=event.target_id,
            details=event.details,
            created_at=event.created_at,
        ),
    )


@dataclass(frozen=True)
class Verdict:
    intact: bool
    events: int
    # The first event that doesn't fit, and why; None when intact
    broken_at: int | None = None
    problem: str | None = None


def verify(events: Sequence[_Event]) -> Verdict:
    """Check one org's chain, given its events ordered by seq."""
    prev = GENESIS
    for expected_seq, event in enumerate(events, start=1):
        if event.seq != expected_seq:
            return Verdict(False, len(events), expected_seq, "an event is missing")
        if event.prev_hash != prev:
            return Verdict(False, len(events), event.seq, "prev_hash doesn't match")
        if hash_of(event) != event.hash:
            return Verdict(False, len(events), event.seq, "hash doesn't match")
        prev = event.hash
    return Verdict(True, len(events))
