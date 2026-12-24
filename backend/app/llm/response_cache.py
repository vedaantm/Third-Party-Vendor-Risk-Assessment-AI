# backend/app/llm/response_cache.py

"""
A cache of model responses for evals (ADR 0026).

The key is the request exactly as it goes to Groq: every message, the
model and every parameter (temperature, max_tokens, reasoning effort, the
JSON schema of a structured call). A change to any of them, such as an
edited prompt or a different snapshot, is a different key; nothing else
is. So a replay whose prompts and input are unchanged gets the answers it
got last time, spends no requests, and gives the same numbers on every run.

Only the eval harness turns it on, with caching(). The API never does: its
prompts carry clients' data, and a production evaluation must see what the
model says today.

Each entry is one JSON file, <root>/<key[:2]>/<key>.json (the key is the
request's sha256, so the name says which request it answers), holding the
request and Groq's raw response, so a change to the cache reads as a diff
in review. What is stored:

  - a response: what Groq returned, converted again on every hit by the
    same code that converts a live one;
  - a json_validate_failed error (400): the model's output did not fit the
    schema, an answer like any other. Rate limits, timeouts and server
    errors say nothing about the request and are never stored.

Modes:

  use      a hit is replayed; a miss calls the model and stores the answer
  only     a hit is replayed; a miss is refused (ResponseCacheMiss) and
           counted, so a run that would need the model says so
  refresh  every call goes to the model, and its answer replaces the entry
"""

import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from app.log import get_logger

log = get_logger(__name__)

# Part of every key: a change to what is stored or how makes every old
# entry a miss instead of a wrong answer
FORMAT = 1

# Set in a replayed generation's generation_info
HIT = "response_cache_hit"

Mode = Literal["use", "only", "refresh"]
MODES: tuple[Mode, ...] = ("use", "only", "refresh")


class ResponseCacheMiss(Exception):
    """only mode: the request has no stored answer."""


class CachedModelError(Exception):
    """A stored json_validate_failed error, raised again on a hit with the same body."""

    def __init__(self, message: str, *, status_code: int, body: Any):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def is_output_error(status_code: int | None, body: Any) -> bool:
    """A 400 json_validate_failed: the model answered, but outside the schema."""
    if status_code != 400 or not isinstance(body, dict):
        return False
    detail = body.get("error", body)
    return isinstance(detail, dict) and detail.get("code") == "json_validate_failed"


def canonical(request: dict) -> str:
    """
    The request as one exact string. Anything that is not plain JSON is
    refused rather than turned into text: an object's text can hold a
    memory address, and the key would then change on every run.
    """
    return json.dumps(
        request, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def key_of(request: dict) -> str:
    return hashlib.sha256(f"{FORMAT}\n{canonical(request)}".encode()).hexdigest()


@dataclass
class Entry:
    response: dict | None = None
    error: dict | None = None  # {"status_code", "message", "body"}


@dataclass
class Stats:
    hits: int = 0
    live: int = 0  # calls that went to the model and were stored
    refused: int = 0  # only mode: misses
    unreadable: int = 0  # entries that could not be used, and were called again
    models: dict[str, int] = field(default_factory=dict)  # live calls per model

    def as_dict(self) -> dict:
        return {
            "hits": self.hits,
            "live": self.live,
            "refused": self.refused,
            "unreadable": self.unreadable,
            "live_by_model": dict(sorted(self.models.items())),
        }


class ResponseCache:
    def __init__(self, root: Path, mode: Mode = "use"):
        if mode not in MODES:
            raise ValueError(f"unknown cache mode {mode!r}; one of {', '.join(MODES)}")
        self.root = Path(root)
        self.mode: Mode = mode
        self.stats = Stats()
        self.used: set[str] = set()  # keys hit or stored by this run

    def path(self, key: str) -> Path:
        return self.root / key[:2] / f"{key}.json"

    def lookup(self, key: str, request: dict) -> Entry | None:
        """The stored answer to this exact request; None to call the model."""
        if self.mode == "refresh":
            return None
        path = self.path(key)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self._unreadable(path, f"not readable: {e}")
            return None
        if data.get("format") != FORMAT or data.get("request") != request:
            # A sha256 collision is not a real risk; a hand-edited or
            # damaged file is, and must not answer for another request
            self._unreadable(path, "does not match the request")
            return None
        entry = Entry(response=data.get("response"), error=data.get("error"))
        if (entry.response is None) == (entry.error is None):
            self._unreadable(path, "holds neither one response nor one error")
            return None
        self.stats.hits += 1
        self.used.add(key)
        return entry

    def _unreadable(self, path: Path, why: str) -> None:
        self.stats.unreadable += 1
        log.warning("response_cache.unreadable", path=str(path), reason=why)

    def refuse(self, key: str, request: dict) -> ResponseCacheMiss:
        self.stats.refused += 1
        model = request.get("params", {}).get("model")
        log.warning("response_cache.refused", key=key, model=model)
        return ResponseCacheMiss(
            f"no stored answer for this {model} request (key {key[:12]}); "
            "replay with --cache use to call the model"
        )

    def store(
        self,
        key: str,
        request: dict,
        *,
        response: dict | None = None,
        error: dict | None = None,
    ) -> None:
        if (response is None) == (error is None):
            raise ValueError("store exactly one of response and error")
        model = str(request.get("params", {}).get("model"))
        self.stats.live += 1
        self.stats.models[model] = self.stats.models.get(model, 0) + 1
        self.used.add(key)
        entry = {
            "format": FORMAT,
            "model": model,
            "stored_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "request": request,
            "response": response,
            "error": error,
        }
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written whole or not at all: a crash never leaves half an entry
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(entry, f, indent=1, sort_keys=True, ensure_ascii=False)
                f.write("\n")
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def entries(self) -> Iterator[Path]:
        yield from sorted(self.root.glob("*/*.json"))

    def prune(self) -> list[Path]:
        """Delete every entry this run did not use. Only after a run of every case."""
        removed = [p for p in self.entries() if p.stem not in self.used]
        for p in removed:
            p.unlink()
        for folder in sorted(self.root.glob("*/")):
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        return removed


_active: ContextVar[ResponseCache | None] = ContextVar(
    "vendoriq_response_cache", default=None
)


def active() -> ResponseCache | None:
    return _active.get()


@contextmanager
def caching(cache: ResponseCache) -> Iterator[ResponseCache]:
    """Model calls made inside this block, and in tasks it starts, use the cache."""
    token = _active.set(cache)
    try:
        yield cache
    finally:
        _active.reset(token)
