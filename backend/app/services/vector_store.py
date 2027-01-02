# backend/app/services/vector_store.py

"""
The RAG store's collections (ADR 0050): the three knowledge_base names,
each one searchable by cosine distance to a query text.

  DbCollection       in the app's database (app/db/vectors.py). On
                     Postgres, pgvector: the ordering and the distances
                     come from `embedding <=> q` through the HNSW index,
                     with hnsw.iterative_scan so a filter never cuts the
                     result short. On SQLite (tests) the rows are ranked
                     with rank() below, exactly.
  MemoryCollection   in this process only, ranked exactly: the eval
                     harness's throwaway store, with the same texts and
                     the same retrieve() as production.

Every collection answers the same three calls: upsert, count, query.
A query's where is equality on metadata, the one filter retrieval uses.

The past-evaluations collection is tenant-owned: every row carries the
org_id its metadata names, each call runs inside that org
(tenant_scope), and on Postgres row-level security enforces it as well
(migration 0012).
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from app.services import embeddings


@dataclass
class Match:
    id: str
    distance: float
    document: str
    metadata: dict


class Collection(Protocol):
    name: str

    async def upsert(
        self, ids: Sequence[str], documents: Sequence[str], metadatas: Sequence[dict]
    ) -> None: ...

    async def count(self, where: dict | None = None) -> int: ...

    async def query(self, text: str, n: int, where: dict | None = None) -> list[Match]:
        """The n nearest, nearest first; fewer if fewer match where."""
        ...


async def embed(texts: Sequence[str]) -> np.ndarray:
    return await asyncio.to_thread(embeddings.embed, list(texts))


def _matches(where: dict | None, metadata: dict) -> bool:
    return all(metadata.get(k) == v for k, v in (where or {}).items())


def rank(q: np.ndarray, rows: list[tuple[str, str, dict, Any]], n: int) -> list[Match]:
    """Exact cosine distance (vectors are unit length); ties keep row order."""
    if not rows or n <= 0:
        return []
    matrix = np.asarray([r[3] for r in rows], dtype=np.float32)
    distances = 1.0 - matrix @ q.astype(np.float32)
    order = np.argsort(distances, kind="stable")[:n]
    return [
        Match(rows[i][0], float(distances[i]), rows[i][1], rows[i][2]) for i in order
    ]


class MemoryCollection:
    def __init__(self, name: str):
        self.name = name
        self._rows: dict[str, tuple[str, dict, np.ndarray]] = {}

    async def upsert(
        self, ids: Sequence[str], documents: Sequence[str], metadatas: Sequence[dict]
    ) -> None:
        vectors = await embed(documents)
        for i, doc, meta, vec in zip(ids, documents, metadatas, vectors, strict=True):
            self._rows[i] = (doc, dict(meta), vec)

    async def count(self, where: dict | None = None) -> int:
        return sum(1 for _d, meta, _v in self._rows.values() if _matches(where, meta))

    async def query(self, text: str, n: int, where: dict | None = None) -> list[Match]:
        rows = [
            (i, doc, meta, vec)
            for i, (doc, meta, vec) in self._rows.items()
            if _matches(where, meta)
        ]
        return rank((await embed([text]))[0], rows, n)
