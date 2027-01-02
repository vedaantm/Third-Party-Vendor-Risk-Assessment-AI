"""
Llama Prompt Guard 2 86M as ONNX, with no app settings (ADR 0046).

The model itself: what `make prompt-guard` checks a fresh export with and
what app.guardrails.prompt_guard scores outside text with. It reads nothing
but the directory it is given, so setting the model up needs no Groq key and
no database.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

MODEL = "meta-llama/Llama-Prompt-Guard-2-86M"
MAX_TOKENS = 512  # the model's context window
STRIDE = 64  # tokens shared by consecutive windows of a long passage
BATCH = 8  # windows per model run


class GuardUnavailable(RuntimeError):
    """The classifier is switched on but can't score (no model, bad files)."""


class Classifier(Protocol):
    @property
    def model_id(self) -> str: ...

    def scores(self, texts: Sequence[str]) -> list[float]:
        """Each text's probability of being an injection: the highest of its windows."""
        ...


# ─── The model ────────────────────────────────────────────────────────────────


class PromptGuard:
    """Llama Prompt Guard 2 86M as ONNX, from a directory `make prompt-guard` wrote."""

    def __init__(self, directory: Path):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        meta_path = directory / "meta.json"
        if not meta_path.is_file():
            raise GuardUnavailable(f"no model in {directory}: run make prompt-guard")
        meta = json.loads(meta_path.read_text())
        if meta.get("model") != MODEL:
            raise GuardUnavailable(
                f"{directory} holds {meta.get('model')!r}, not {MODEL}"
            )
        self._np = np
        self.meta = meta
        self._malicious = int(meta["malicious_index"])
        self._tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self._tokenizer.no_padding()
        self._tokenizer.enable_truncation(max_length=MAX_TOKENS, stride=STRIDE)
        self._pad = int(meta["pad_token_id"])
        options = ort.SessionOptions()
        options.intra_op_num_threads = int(meta.get("threads", 0)) or 0
        self._session = ort.InferenceSession(
            str(directory / meta["onnx"]), options, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}
        self._lock = threading.Lock()  # one run at a time: the threads are the model's

    @property
    def model_id(self) -> str:
        return f"{MODEL}@{self.meta['revision']}/{self.meta['onnx']}"

    def windows(self, text: str) -> list[list[int]]:
        encoding = self._tokenizer.encode(text)
        return [encoding.ids] + [o.ids for o in encoding.overflowing]

    def _run(self, batch: list[list[int]]) -> list[float]:
        np = self._np
        width = max(len(ids) for ids in batch)
        ids = np.full((len(batch), width), self._pad, dtype=np.int64)
        mask = np.zeros((len(batch), width), dtype=np.int64)
        for row, window in enumerate(batch):
            ids[row, : len(window)] = window
            mask[row, : len(window)] = 1
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self._inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        with self._lock:
            (logits,) = self._session.run(["logits"], feed)
        logits = logits - logits.max(axis=1, keepdims=True)
        probs = np.exp(logits) / np.exp(logits).sum(axis=1, keepdims=True)
        return [float(p) for p in probs[:, self._malicious]]

    def scores(self, texts: Sequence[str]) -> list[float]:
        owners: list[int] = []
        windows: list[list[int]] = []
        for i, text in enumerate(texts):
            for window in self.windows(text):
                owners.append(i)
                windows.append(window)
        best = [0.0] * len(texts)
        for start in range(0, len(windows), BATCH):
            chunk = windows[start : start + BATCH]
            for owner, score in zip(
                owners[start : start + BATCH], self._run(chunk), strict=True
            ):
                best[owner] = max(best[owner], score)
        return best
