# backend/scripts/seed_knowledge.py

"""
Write the shared RAG texts (knowledge_base.BENCHMARK_DOCS and
COMPLIANCE_DOCS) and their embeddings into knowledge_chunks (ADR 0050).

    python -m scripts.seed_knowledge          (make migrate; the container, at start)

Connects as the database owner (MIGRATION_DATABASE_URL, else
DATABASE_URL): the app may only read the table. An upsert by the texts'
stable ids, so running it again only brings the rows in line with the
code; a text removed from the code is removed from the table.
"""

import asyncio
import sys

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.database import build_engine
from app.db.models import KnowledgeChunk
from app.log import get_logger
from app.services import knowledge_base as kb
from app.settings import settings

log = get_logger("scripts.seed_knowledge")


async def seed(sessions: async_sessionmaker) -> int:
    await kb.seed(kb.db_collections(sessions))
    keep = [d["id"] for d in kb.BENCHMARK_DOCS + kb.COMPLIANCE_DOCS]
    async with sessions() as db:
        gone = await db.execute(
            delete(KnowledgeChunk).where(KnowledgeChunk.id.not_in(keep))
        )
        await db.commit()
    removed = gone.rowcount or 0  # type: ignore[attr-defined]
    log.info("rag.seeded", chunks=len(keep), removed=removed)
    return len(keep)


async def run() -> int:
    secret = settings.migration_database_url or settings.database_url
    engine = build_engine(secret.get_secret_value(), pooled=False)
    try:
        return await seed(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


def main() -> int:
    try:
        written = asyncio.run(run())
    except Exception as e:
        log.exception("rag.seed_failed")
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"knowledge base: {written} chunks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
