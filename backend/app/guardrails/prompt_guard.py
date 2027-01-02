"""
Llama Prompt Guard 2 over outside text (Phase 3, item 3; ADR 0046).

Every passage someone outside wrote (a trust-page or filing window for the
certification judge, a news item, a certification quote, a page of an
uploaded document) is scored before any prompt sees it. A passage scored at
or above the threshold is dropped, the evaluation gets the red flag
RED_FLAG, and its decision is forced to REVIEW (meta_agent).

The model is Meta's Llama Prompt Guard 2 86M, run on CPU as ONNX with the
tokenizers and onnxruntime packages the app already has. `make prompt-guard`
downloads Meta's weights (gated: HF_TOKEN), converts them and writes them to
PROMPT_GUARD_DIR with meta.json, the license and the notice.

Who scores is a context variable, like the LLM response cache: production
uses the model named by the settings, tests a fake, an eval replay the
committed verdicts (Verdicts). When the setting is "on" and the model can't
be loaded, nothing is skipped silently: the check is "unavailable", which
forces REVIEW too.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.guardrails.prompt_guard_model import (
    Classifier,
    GuardUnavailable,
    PromptGuard,
)
from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

RED_FLAG = "possible prompt injection on vendor-controlled page"
UNAVAILABLE_FLAG = "the prompt-injection check could not run"
EXCERPT_CHARS = 160

Status = Literal["checked", "off", "unavailable"]


_loaded: dict[str, PromptGuard] = {}
_load_lock = threading.Lock()


def _production() -> PromptGuard:
    directory = str(Path(settings.prompt_guard_dir).resolve())
    with _load_lock:
        if directory not in _loaded:
            try:
                _loaded[directory] = PromptGuard(Path(directory))
            except GuardUnavailable:
                raise
            except Exception as e:  # a broken file, a missing package
                raise GuardUnavailable(f"could not load {directory}: {e}") from e
            log.info("prompt_guard.loaded", model=_loaded[directory].model_id)
        return _loaded[directory]


# ─── Recorded verdicts, for eval replays ──────────────────────────────────────


class VerdictMiss(RuntimeError):
    """A replay needed a verdict the committed file doesn't hold."""


@dataclass
class Verdicts:
    """
    Scores recorded per (model, text), so an eval replay and CI need no model
    (like the LLM response cache, ADR 0022). mode "only" raises VerdictMiss
    for a text it hasn't recorded; "use" asks the model and records it.
    """

    path: Path
    mode: Literal["use", "only"] = "only"
    model: Classifier | None = None
    _scores: dict[str, float] = field(default_factory=dict)
    _dirty: bool = False
    missed: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.path.is_file():
            self._scores = json.loads(self.path.read_text())["scores"]

    @property
    def model_id(self) -> str:
        return self._model().model_id if self.mode == "use" else self._recorded_model()

    def _recorded_model(self) -> str:
        if self.path.is_file():
            return str(json.loads(self.path.read_text())["model"])
        return "none recorded"

    def _model(self) -> Classifier:
        if self.model is None:
            try:
                self.model = _production()
            except GuardUnavailable as e:
                # An eval must say what it couldn't score, never score it
                # as "unavailable" (which would send the case to REVIEW)
                raise VerdictMiss(f"a verdict is missing and {e}") from e
        return self.model

    @staticmethod
    def key(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def scores(self, texts: Sequence[str]) -> list[float]:
        keys = [self.key(t) for t in texts]
        todo = [t for t, k in zip(texts, keys, strict=True) if k not in self._scores]
        if todo:
            if self.mode == "only":
                self.missed += [self.key(t) for t in todo]
                raise VerdictMiss(
                    f"{len(todo)} passage(s) have no recorded verdict: "
                    "record them with make eval-guard (needs the model)"
                )
            model = self._model()
            if self.path.is_file() and self._recorded_model() != model.model_id:
                raise VerdictMiss(
                    f"{self.path} was recorded with {self._recorded_model()}, "
                    f"not {model.model_id}: record every verdict again"
                )
            for text, score in zip(todo, model.scores(todo), strict=True):
                self._scores[self.key(text)] = round(score, 6)
            self._dirty = True
        return [self._scores[k] for k in keys]

    def save(self) -> None:
        if not self._dirty:
            return
        body = {
            "model": self._model().model_id,
            "scores": dict(sorted(self._scores.items())),
        }
        self.path.write_text(json.dumps(body, indent=0, sort_keys=True) + "\n")
        self._dirty = False


# ─── Who scores ───────────────────────────────────────────────────────────────

_active: ContextVar[Classifier | None] = ContextVar(
    "vendoriq_prompt_guard", default=None
)


@contextmanager
def classifying(classifier: Classifier) -> Iterator[Classifier]:
    """Passages screened inside this block, and in tasks it starts, use classifier."""
    token = _active.set(classifier)
    try:
        yield classifier
    finally:
        _active.reset(token)


def current() -> Classifier | None:
    """The classifier to use; None when switched off. Raises GuardUnavailable."""
    chosen = _active.get()
    if chosen is not None:
        return chosen
    if settings.prompt_guard == "off":
        return None
    return _production()


# ─── Screening ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Finding:
    """A passage the classifier flagged, and so dropped."""

    source: str  # "trust page", "news", "certification evidence", "document"
    where: str  # a URL, an outlet, a page number
    score: float
    excerpt: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Screened:
    kept: list[int]  # indexes of the passages that may reach a prompt
    findings: list[Finding]
    status: Status
    model: str | None = None


def screen(
    texts: Sequence[str], source: str, where: Sequence[str] | None = None
) -> Screened:
    """
    Score texts and keep those under the threshold. Empty texts are kept
    without scoring. Never raises: an unavailable classifier keeps every
    text and says so, and the caller's evaluation is forced to REVIEW.
    """
    where = where or [""] * len(texts)
    todo = [i for i, t in enumerate(texts) if t and t.strip()]
    try:
        classifier = current()
        if classifier is None:
            return Screened(list(range(len(texts))), [], "off")
        scores = classifier.scores([texts[i] for i in todo]) if todo else []
        model = classifier.model_id
    except VerdictMiss:
        raise  # an eval replay must say what's missing, not quietly pass
    except Exception as e:  # noqa: BLE001 - any failure: unchecked, which forces REVIEW
        log.error("prompt_guard.unavailable", source=source, error=str(e)[:300])
        return Screened(list(range(len(texts))), [], "unavailable")
    flagged = {
        i: s
        for i, s in zip(todo, scores, strict=True)
        if s >= settings.prompt_guard_threshold
    }
    findings = [
        Finding(
            source, where[i], round(s, 4), " ".join(texts[i].split())[:EXCERPT_CHARS]
        )
        for i, s in flagged.items()
    ]
    for f in findings:
        log.warning(
            "prompt_guard.flagged", source=f.source, where=f.where, score=f.score
        )
    return Screened(
        [i for i in range(len(texts)) if i not in flagged], findings, "checked", model
    )


async def ascreen(
    texts: Sequence[str], source: str, where: Sequence[str] | None = None
) -> Screened:
    """screen() off the event loop: the model runs on CPU."""
    return await asyncio.to_thread(screen, texts, source, where)


def combine(*statuses: Status) -> Status:
    """The weakest of several checks: unavailable, then off, then checked."""
    for status in ("unavailable", "off"):
        if status in statuses:
            return status  # type: ignore[return-value]
    return "checked"


def merge(*checks: dict | None) -> dict | None:
    """
    Several results' "injection" entries ({status, findings}) as one, so a
    finding survives every step that rebuilds a result (web and filing
    judgements, discover_certifications). None when no check ran.
    """
    ran = [c for c in checks if c]
    if not ran:
        return None
    return {
        "status": combine(*(c.get("status") or "off" for c in ran)),
        "findings": [f for c in ran for f in c.get("findings") or []],
    }
