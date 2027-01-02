# backend/app/db/vectors.py

"""
The RAG store's collections in the app's database (ADR 0050); the shared
interface and the in-memory twin are in app/services/vector_store.py.

knowledge_chunks holds the shared texts; evaluation_embeddings the
tenant-owned past evaluations, each call inside the org its filter or its
rows name (tenant_scope), with row-level security on Postgres as well.
"""

import contextlib
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError

from app.db import tenant
from app.db.models import EvaluationEmbedding, KnowledgeChunk
from app.log import get_logger
from app.services.vector_store import Match, embed, rank

log = get_logger(__name__)

_old_pgvector = False


async def _complete_scans(db: Any) -> None:
    """
    Make a filtered HNSW scan return all n rows it is asked for. pgvector
    0.8 and later: an iterative scan, in exact distance order. Before 0.8
    there is no such setting, and HNSW would stop at ef_search candidates
    before the org filter, so the query scans exactly instead.
    """
    global _old_pgvector
    if not _old_pgvector:
        try:
            async with db.begin_nested():
                await db.execute(sql("SET LOCAL hnsw.iterative_scan = strict_order"))
            return
        except DBAPIError:
            _old_pgvector = True
            log.warning("rag.pgvector_without_iterative_scan", fallback="exact scan")
    await db.execute(sql("SET LOCAL enable_indexscan = off"))


class DbCollection:
    """
    A collection in the app's database. sessions is an async_sessionmaker;
    tenant=True for the past evaluations (EvaluationEmbedding), else a
    named part of the shared KnowledgeChunk table.
    """

    def __init__(self, name: str, sessions: Any, *, tenant_owned: bool = False):
        self.name = name
        self._sessions = sessions
        self._tenant = tenant_owned

    @property
    def _model(self) -> Any:
        return EvaluationEmbedding if self._tenant else KnowledgeChunk

    def _where(self, stmt: Any, where: dict | None) -> Any:
        model = self._model
        if not self._tenant:
            stmt = stmt.where(model.collection == self.name)
        for key, value in (where or {}).items():
            if self._tenant and key == "org_id":
                stmt = stmt.where(model.org_id == value)
            else:
                stmt = stmt.where(model.meta[key].as_string() == str(value))
        return stmt

    def _scope(self, where: dict | None) -> Any:
        """The org a tenant-owned call runs in: the one its filter names."""
        if self._tenant:
            org = (where or {}).get("org_id")
            if not org:
                raise ValueError("past evaluations are read for one org_id")
            return tenant.tenant_scope(org)
        return contextlib.nullcontext()

    async def upsert(
        self, ids: Sequence[str], documents: Sequence[str], metadatas: Sequence[dict]
    ) -> None:
        if not ids:
            return
        vectors = await embed(documents)
        now = datetime.now(UTC)
        rows = []
        for i, doc, meta, vec in zip(ids, documents, metadatas, vectors, strict=True):
            # Column names: the meta attribute is the metadata column
            row: dict[str, Any] = {"id": i, "document": doc, "metadata": dict(meta)}
            row["embedding"] = vec.tolist()
            if self._tenant:
                row |= {
                    "org_id": meta["org_id"],
                    "vendor_name": meta["vendor_name"],
                    "created_at": now,
                }
            else:
                row["collection"] = self.name
            rows.append(row)
        orgs = {r.get("org_id") for r in rows}
        if self._tenant and len(orgs) != 1:
            raise ValueError("one upsert writes one org's past evaluations")
        table = self._model.__table__
        with self._scope({"org_id": orgs.pop()} if self._tenant else None):
            async with self._sessions() as db:
                postgres = db.bind.dialect.name == "postgresql"
                for row in rows:
                    stmt = (pg_insert if postgres else sqlite_insert)(table).values(row)
                    # Saved again: new text and vector, same row, same org,
                    # first-saved time kept
                    changed = {
                        c: stmt.excluded[c]
                        for c in row
                        if c not in ("id", "org_id", "created_at")
                    }
                    await db.execute(
                        stmt.on_conflict_do_update(index_elements=["id"], set_=changed)
                    )
                await db.commit()

    async def count(self, where: dict | None = None) -> int:
        with self._scope(where):
            async with self._sessions() as db:
                stmt = self._where(select(func.count()).select_from(self._model), where)
                return int((await db.execute(stmt)).scalar_one())

    async def query(self, text: str, n: int, where: dict | None = None) -> list[Match]:
        if n <= 0:
            return []
        q = (await embed([text]))[0]
        model = self._model
        with self._scope(where):
            async with self._sessions() as db:
                if db.bind.dialect.name != "postgresql":
                    stmt = self._where(
                        select(model.id, model.document, model.meta, model.embedding),
                        where,
                    ).order_by(model.id)
                    rows = [tuple(r) for r in (await db.execute(stmt)).all()]
                    return rank(q, rows, n)
                await _complete_scans(db)
                distance = model.embedding.cosine_distance(q.tolist()).label("distance")
                stmt = (
                    self._where(
                        select(model.id, model.document, model.meta, distance), where
                    )
                    .order_by(distance, model.id)
                    .limit(n)
                )
                return [
                    Match(i, float(d), doc, meta or {})
                    for i, doc, meta, d in (await db.execute(stmt)).all()
                ]
