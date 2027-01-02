# backend/app/orchestrator/sources.py

"""
Where an evaluation's input comes from (ADR 0022).

The pipeline (orchestrator/pipeline.py) asks a DataSource for everything
it reads from the outside world: financials, sanctions and news,
certifications, and the RAG context for each agent. Three sources:

  LiveSource       the real collectors (yfinance, EDGAR, OFAC, the web,
                   the RAG store). Production uses it, with the certification
                   cache; recording uses it without.
  RecordingSource  wraps a source and keeps every call and its answer: a
                   Snapshot, saved once per eval case.
  ReplaySource     answers from a Snapshot and nothing else. A call the
                   snapshot does not hold (other arguments: the pipeline
                   changed what it asks for) raises SnapshotMismatch,
                   instead of quietly evaluating something else.

A recorded answer is passed through JSON before the pipeline sees it, so
the recording run and every replay get exactly the same values.
"""

import asyncio
import copy
import datetime as dt
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from app.log import get_logger
from app.services import intel_cache
from app.services.companies.identity import VendorIdentity
from app.services.compliance_discovery import discover_certifications
from app.services.scraper import scrape_vendor_compliance, scrape_vendor_financials

log = get_logger(__name__)

# 2: financials and certifications are asked for a VendorIdentity, which
# the snapshot records (ADR 0024)
SNAPSHOT_SCHEMA = 2

# progress callback: (what is happening, percent done)
Step = Callable[[str, int], Awaitable[None]]


async def no_step(_text: str, _progress: int) -> None:
    return None


class DataSource(Protocol):
    async def financials(self, vendor: VendorIdentity) -> dict: ...

    async def compliance(self, vendor_name: str, industry: str | None) -> dict: ...

    async def certifications(self, vendor: VendorIdentity, step: Step) -> dict: ...

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str: ...


# ─── Live ─────────────────────────────────────────────────────────────────────

# (cache key) -> cached discovery or None; (cache key, discovery) -> None.
# The key is VendorIdentity.cache_key: the company, not the name typed.
CacheRead = Callable[[str], Awaitable[dict | None]]
CacheWrite = Callable[[str, dict], Awaitable[None]]


class LiveSource:
    """
    The real collectors. Without cache functions, certifications are always
    discovered fresh; with shared_cache, financials and compliance go
    through the shared intelligence cache (ADR 0050). Recording uses
    neither: a snapshot is of the world as it is now.
    """

    def __init__(
        self,
        read_cache: CacheRead | None = None,
        write_cache: CacheWrite | None = None,
        *,
        shared_cache: bool = False,
    ):
        self._read_cache = read_cache
        self._write_cache = write_cache
        self._shared_cache = shared_cache

    async def _through_cache(
        self, kind: str, cache_key: str, collect: Callable[[], dict]
    ) -> dict:
        if self._shared_cache:
            cached = await intel_cache.read(kind, cache_key)
            if cached is not None:
                return cached
        # The scrapers block (yfinance, HTTP): each runs in a thread, so the
        # collectors really run side by side (ADR 0049)
        value = plain(await asyncio.to_thread(collect))
        if self._shared_cache:
            await intel_cache.write(kind, cache_key, value)
        return value

    async def financials(self, vendor: VendorIdentity) -> dict:
        return await self._through_cache(
            intel_cache.FINANCIALS,
            intel_cache.key(intel_cache.FINANCIALS, vendor.cache_key),
            lambda: scrape_vendor_financials(vendor),
        )

    async def compliance(self, vendor_name: str, industry: str | None) -> dict:
        return await self._through_cache(
            intel_cache.COMPLIANCE,
            intel_cache.key(intel_cache.COMPLIANCE, vendor_name, industry),
            lambda: scrape_vendor_compliance(vendor_name, industry=industry),
        )

    async def certifications(self, vendor: VendorIdentity, step: Step) -> dict:
        if self._read_cache is not None:
            cached = await self._read_cache(vendor.cache_key)
            if cached is not None:
                return cached
        await step("Discovering certifications: EDGAR → FedRAMP → CSA STAR", 20)
        found = await discover_certifications(vendor)
        if self._write_cache is not None:
            # CSA_STAR alone is what a rate-limited run finds, and a registry
            # that could not be read would stay missing for the cache's week:
            # neither is worth caching
            thin = not [
                c for c in found.get("certifications_found", []) if c != "CSA_STAR"
            ]
            # The cache keeps no injection check (ADR 0046): a result whose
            # passages were flagged, or could not be checked, is discovered
            # again each time, so every evaluation of the vendor is flagged
            injection = found.get("injection") or {}
            if injection.get("findings") or injection.get("status") == "unavailable":
                log.info(
                    "cert_cache.write_skipped",
                    vendor=vendor.name,
                    reason="injection_check",
                    status=injection.get("status"),
                    findings=len(injection.get("findings") or []),
                )
            elif found.get("sources_unavailable"):
                log.info(
                    "cert_cache.write_skipped",
                    vendor=vendor.name,
                    reason="source_unavailable",
                    sources=found["sources_unavailable"],
                )
            elif thin:
                log.info(
                    "cert_cache.write_skipped",
                    vendor=vendor.name,
                    reason="thin_results",
                )
            else:
                await self._write_cache(vendor.cache_key, found)
        return found

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str:
        # Imported here: a replay never retrieves, and needs no database
        from app.services import rag_service

        return await rag_service.retrieve_context(
            vendor_name=vendor_name,
            industry=industry,
            domain=domain,
            org_id=org_id,
        )


# ─── Snapshots ────────────────────────────────────────────────────────────────


class SnapshotError(Exception):
    """A snapshot that cannot be read, or is not for this case."""


class SnapshotMismatch(SnapshotError):
    """The pipeline asked for something the snapshot did not record."""


def _encode(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    item = getattr(value, "item", None)  # numpy scalars
    if callable(item):
        return item()
    raise TypeError(f"cannot snapshot a {type(value).__name__}")


def plain(value: Any) -> Any:
    """value as JSON gives it back: what a replay will see."""
    return json.loads(json.dumps(value, default=_encode))


def _key(method: str, args: dict) -> str:
    return method + json.dumps(args, sort_keys=True)


@dataclass
class Snapshot:
    case_id: str
    vendor_name: str
    identity: dict  # VendorIdentity.as_dict() of the company recorded
    client_profile: dict
    org_id: str
    calls: list[dict] = field(default_factory=list)  # {"method", "args", "result"}
    recorded_at: str = ""
    code_version: str = ""

    def to_json(self) -> str:
        body = {
            "schema": SNAPSHOT_SCHEMA,
            "case_id": self.case_id,
            "vendor_name": self.vendor_name,
            "identity": self.identity,
            "client_profile": self.client_profile,
            "org_id": self.org_id,
            "recorded_at": self.recorded_at,
            "code_version": self.code_version,
            "calls": self.calls,
        }
        return json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    @classmethod
    def from_json(cls, text: str, source: str = "snapshot") -> "Snapshot":
        try:
            body = json.loads(text)
        except ValueError as e:
            raise SnapshotError(f"{source}: not valid JSON ({e})") from e
        if not isinstance(body, dict) or body.get("schema") != SNAPSHOT_SCHEMA:
            got = body.get("schema") if isinstance(body, dict) else None
            raise SnapshotError(
                f"{source}: schema {got!r}, expected {SNAPSHOT_SCHEMA}; record it again"
            )
        try:
            calls = body["calls"]
            if not all({"method", "args", "result"} <= set(c) for c in calls):
                raise KeyError("calls[].method/args/result")
            return cls(
                case_id=body["case_id"],
                vendor_name=body["vendor_name"],
                identity=body["identity"],
                client_profile=body["client_profile"],
                org_id=body["org_id"],
                calls=calls,
                recorded_at=body.get("recorded_at", ""),
                code_version=body.get("code_version", ""),
            )
        except (KeyError, TypeError) as e:
            raise SnapshotError(f"{source}: missing {e}") from e

    def save(self, path: Path) -> None:
        """Written whole or not at all: a failed write never leaves half a snapshot."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(self.to_json())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @classmethod
    def load(cls, path: Path) -> "Snapshot":
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as e:
            raise SnapshotError(f"{path}: no snapshot; record it first") from e
        return cls.from_json(text, source=str(path))


class RecordingSource:
    """Asks inner, and keeps each call and its answer (as JSON gives it back)."""

    def __init__(self, inner: DataSource, snapshot: Snapshot):
        self.inner = inner
        self.snapshot = snapshot
        self._seen: dict[str, Any] = {}

    def _keep(self, method: str, args: dict, result: Any) -> Any:
        value = plain(result)
        key = _key(method, args)
        if key not in self._seen:
            self._seen[key] = value
            self.snapshot.calls.append(
                {"method": method, "args": args, "result": value}
            )
        return copy.deepcopy(value)

    async def financials(self, vendor: VendorIdentity) -> dict:
        args = {"vendor": vendor.as_dict()}
        return self._keep("financials", args, await self.inner.financials(vendor))

    async def compliance(self, vendor_name: str, industry: str | None) -> dict:
        args = {"vendor_name": vendor_name, "industry": industry}
        return self._keep(
            "compliance", args, await self.inner.compliance(vendor_name, industry)
        )

    async def certifications(self, vendor: VendorIdentity, step: Step) -> dict:
        args = {"vendor": vendor.as_dict()}
        return self._keep(
            "certifications", args, await self.inner.certifications(vendor, step)
        )

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str:
        args = {
            "vendor_name": vendor_name,
            "industry": industry,
            "domain": domain,
            "org_id": org_id,
        }
        result = await self.inner.rag_context(vendor_name, industry, domain, org_id)
        return self._keep("rag_context", args, result)


class ReplaySource:
    """Answers only from the snapshot; never reaches the outside world."""

    def __init__(self, snapshot: Snapshot):
        self.snapshot = snapshot
        self._answers = {
            _key(c["method"], c["args"]): c["result"] for c in snapshot.calls
        }

    def _answer(self, method: str, args: dict) -> Any:
        try:
            # A copy: the pipeline may change what it is given, and the
            # next replay must see the original
            return copy.deepcopy(self._answers[_key(method, args)])
        except KeyError:
            recorded = [c["args"] for c in self.snapshot.calls if c["method"] == method]
            raise SnapshotMismatch(
                f"{self.snapshot.case_id}: the pipeline asked {method}({args}), "
                f"but the snapshot recorded {recorded or 'no such call'}; record it again"
            ) from None

    async def financials(self, vendor: VendorIdentity) -> dict:
        return self._answer("financials", {"vendor": vendor.as_dict()})

    async def compliance(self, vendor_name: str, industry: str | None) -> dict:
        return self._answer(
            "compliance", {"vendor_name": vendor_name, "industry": industry}
        )

    async def certifications(self, vendor: VendorIdentity, step: Step) -> dict:
        return self._answer("certifications", {"vendor": vendor.as_dict()})

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str:
        return self._answer(
            "rag_context",
            {
                "vendor_name": vendor_name,
                "industry": industry,
                "domain": domain,
                "org_id": org_id,
            },
        )
