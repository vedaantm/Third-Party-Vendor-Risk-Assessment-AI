"""The RAG store in Postgres with pgvector (ADR 0050)

Replaces the Chroma folder (ADR 0010), which only one machine could open:

- the vector extension;
- knowledge_chunks: the shared reference texts and their embeddings. No
  org's data; the app may only read it, scripts/seed_knowledge.py writes
  it as the owner;
- evaluation_embeddings: each completed evaluation, tenant-owned, with
  org_id NOT NULL and the same row-level security policy as every other
  tenant table. The app may read, add and update (an evaluation saved
  again is an upsert), never delete;
- an HNSW index on each embedding for cosine distance (vector_cosine_ops).

Past evaluations are copied in from the evaluations table by
scripts/backfill_evaluation_embeddings.py, not here: embedding them needs
the model, which a migration should not load.

Revision ID: 0012
Revises: 0011
Create Date: 2027-01-02

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
TENANT_TABLES = ("evaluation_embeddings",)  # tests/test_rls.py reads this
ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"
DIMENSIONS = 384


def _embedding() -> sa.types.TypeEngine:
    return Vector(DIMENSIONS).with_variant(sa.JSON(), "sqlite")


def _document() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("collection", sa.String(50), nullable=False),
        sa.Column("document", sa.Text(), nullable=False),
        sa.Column("metadata", _document(), nullable=False),
        sa.Column("embedding", _embedding(), nullable=False),
    )
    op.create_index(
        "ix_knowledge_chunks_collection", "knowledge_chunks", ["collection"]
    )

    op.create_table(
        "evaluation_embeddings",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("org_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("vendor_name", sa.String(255), nullable=False),
        sa.Column("document", sa.Text(), nullable=False),
        sa.Column("metadata", _document(), nullable=False),
        sa.Column("embedding", _embedding(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_evaluation_embeddings_org_id", "evaluation_embeddings", ["org_id"]
    )

    for table in ("knowledge_chunks", "evaluation_embeddings"):
        # HNSW for cosine distance on Postgres; a plain index elsewhere
        op.create_index(
            f"ix_{table}_embedding",
            table,
            ["embedding"],
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        )

    if not postgres:
        return

    op.execute(f"GRANT SELECT ON knowledge_chunks TO {APP_ROLE}")

    op.execute(f"GRANT SELECT, INSERT, UPDATE ON evaluation_embeddings TO {APP_ROLE}")
    op.execute("ALTER TABLE evaluation_embeddings ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE evaluation_embeddings FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON evaluation_embeddings TO {APP_ROLE} "
        f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
    )


def downgrade() -> None:
    op.drop_table("evaluation_embeddings")
    op.drop_table("knowledge_chunks")
    # The extension stays: other databases' objects may use it
