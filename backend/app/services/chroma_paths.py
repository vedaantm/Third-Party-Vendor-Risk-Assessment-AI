# backend/app/services/chroma_paths.py

"""
Where the production vector store lives, and the guard that keeps tests out
of it. Separate from rag_service so scripts can use the guard without
importing rag_service, which opens and seeds the store at import time.
"""

from pathlib import Path

# The production vector store, relative to this file (backend/chroma_db).
REAL_CHROMA_DIR = Path(__file__).resolve().parents[2] / "chroma_db"


def guard_chroma_path(path: str, under_pytest: bool) -> None:
    """
    Refuse to open the real backend/chroma_db while running under pytest.
    Importing rag_service seeds (writes to) the store, and backend/.env sets
    CHROMA_PATH to the real directory with override=True via
    app.db.database — so a test that imports the app could otherwise write
    to production data. Tests must point CHROMA_PATH at a throwaway directory
    (tests/conftest.py does).
    """
    if not under_pytest:
        return
    resolved = Path(path).resolve()
    real = REAL_CHROMA_DIR.resolve()
    if resolved == real or real in resolved.parents:
        raise RuntimeError(
            f"Refusing to open the real ChromaDB at {resolved} under pytest. "
            f"Set CHROMA_PATH to a temporary directory for tests."
        )
