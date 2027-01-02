# backend/app/services/embeddings.py

"""
Text embeddings for the RAG store (ADR 0050): all-MiniLM-L6-v2 as ONNX,
384 numbers per text, unit length, so cosine distance is 1 - dot product.

The same model, files and arithmetic Chroma's ONNXMiniLM_L6_V2 used while
the store was Chroma (ADR 0010), kept here so the vectors, and therefore
what retrieval ranks first, do not change with the move to pgvector
(tests/test_embeddings.py compared the two before chromadb was removed):

  - the archive Chroma publishes, checked against its SHA-256, in the same
    cache folder (~/.cache/chroma/onnx_models/all-MiniLM-L6-v2), so a
    machine or CI cache that has it downloads nothing;
  - the tokenizer truncated and padded to 256 tokens;
  - input_ids, attention_mask and all-zero token_type_ids, as int64;
  - mean pooling over the attention mask, then L2 normalisation;
  - batches of 32.

The model loads on first use. python -m app.services.embeddings downloads
it ahead of time: the Docker image does, into EMBEDDING_MODEL_DIR, so a
container never fetches it.
"""

import hashlib
import os
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import structlog

# structlog directly (what app.log.get_logger returns), so the Docker build
# can run this file alone to download the model before the app is copied
log = structlog.stdlib.get_logger(__name__)

MODEL_NAME = "all-MiniLM-L6-v2"
DIMENSIONS = 384
MAX_TOKENS = 256
BATCH_SIZE = 32
MODEL_URL = "https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz"
MODEL_SHA256 = "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"
ARCHIVE = "onnx.tar.gz"
FOLDER = "onnx"
FILES = (
    "config.json",
    "model.onnx",
    "special_tokens_map.json",
    "tokenizer_config.json",
    "tokenizer.json",
    "vocab.txt",
)
DOWNLOAD_SECONDS = 120


def model_dir() -> Path:
    override = os.environ.get("EMBEDDING_MODEL_DIR")
    if override:
        return Path(override)
    return Path.home() / ".cache" / "chroma" / "onnx_models" / MODEL_NAME


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download() -> Path:
    """The model's folder, downloaded and checked first if any file is missing."""
    root = model_dir()
    folder = root / FOLDER
    if all((folder / f).is_file() for f in FILES):
        return folder
    root.mkdir(parents=True, exist_ok=True)
    archive = root / ARCHIVE
    if not archive.is_file() or _sha256(archive) != MODEL_SHA256:
        log.info("embeddings.downloading", url=MODEL_URL)
        fd, tmp = tempfile.mkstemp(dir=root, prefix=".onnx.", suffix=".part")
        try:
            with (
                os.fdopen(fd, "wb") as out,
                httpx.stream(
                    "GET", MODEL_URL, timeout=DOWNLOAD_SECONDS, follow_redirects=True
                ) as resp,
            ):
                resp.raise_for_status()
                for block in resp.iter_bytes(1 << 20):
                    out.write(block)
            if _sha256(Path(tmp)) != MODEL_SHA256:
                raise RuntimeError(f"{MODEL_URL}: the download's SHA-256 is wrong")
            os.replace(tmp, archive)
        finally:
            Path(tmp).unlink(missing_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(path=root, filter="data")
    missing = [f for f in FILES if not (folder / f).is_file()]
    if missing:
        raise RuntimeError(f"{archive}: missing {', '.join(missing)}")
    return folder


class MiniLM:
    """Loaded once per process, on first use; safe to call from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokenizer: Any = None
        self._session: Any = None

    def _load(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            import onnxruntime as ort
            from tokenizers import Tokenizer

            folder = download()
            tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
            tokenizer.enable_truncation(max_length=MAX_TOKENS)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]", length=MAX_TOKENS)
            options = ort.SessionOptions()
            options.log_severity_level = 3
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._session = ort.InferenceSession(
                str(folder / "model.onnx"),
                providers=["CPUExecutionProvider"],
                sess_options=options,
            )
            self._tokenizer = tokenizer

    def embed(self, texts: list[str]) -> np.ndarray:
        """float32, one unit-length row of DIMENSIONS per text."""
        if not texts:
            return np.zeros((0, DIMENSIONS), dtype=np.float32)
        self._load()
        batches = []
        for start in range(0, len(texts), BATCH_SIZE):
            encoded = [
                self._tokenizer.encode(t) for t in texts[start : start + BATCH_SIZE]
            ]
            ids = np.array([e.ids for e in encoded], dtype=np.int64)
            mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
            hidden = self._session.run(
                None,
                {
                    "input_ids": ids,
                    "attention_mask": mask,
                    "token_type_ids": np.zeros_like(ids),
                },
            )[0]
            weights = np.broadcast_to(np.expand_dims(mask, -1), hidden.shape)
            pooled = np.sum(hidden * weights, 1) / np.clip(
                weights.sum(1), a_min=1e-9, a_max=None
            )
            norm = np.linalg.norm(pooled, axis=1)
            norm[norm == 0] = 1e-12
            batches.append((pooled / norm[:, np.newaxis]).astype(np.float32))
        return np.concatenate(batches)


_model = MiniLM()


def embed(texts: list[str]) -> np.ndarray:
    return _model.embed(texts)


if __name__ == "__main__":
    log.info("embeddings.ready", folder=str(download()))
