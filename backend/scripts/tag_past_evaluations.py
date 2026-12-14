# backend/scripts/tag_past_evaluations.py

"""
One-off: give every past-evaluation entry in ChromaDB an org_id (ADR 0010).

Entries written before Phase 1 item 6 have no org_id. retrieve_context now
filters on it, so they are never returned to anyone. This tags them with
DEFAULT_ORG_ID, the same org migration 0004 gave their rows in the SQL
`evaluations` table (the Chroma id is the evaluation_id), so the two stores
agree. Entries that already have an org_id are left alone.

Tagging rather than deleting: an untagged entry belongs to the same
pre-tenancy data as its SQL row, so its org is known to be the backfill org.
Like that row, it stays hidden from every org until it is reassigned.

Dry run by default; --apply writes. Run from backend/, with the API stopped:

    uv run python -m scripts.tag_past_evaluations            # report only
    uv run python -m scripts.tag_past_evaluations --apply    # tag them
    uv run python -m scripts.tag_past_evaluations --path /some/chroma_db

Does not import app.services.rag_service, which opens and seeds the store at
import time. Under pytest it refuses the real backend/chroma_db before
opening anything. A path with no store is reported and left untouched;
nothing is created.
"""

import argparse
import sys
from pathlib import Path
from typing import Any

from app.services.chroma_paths import guard_chroma_path
from app.settings import settings

PAST_EVALUATIONS = "vendor_evaluations"  # rag_service.PAST_EVALUATIONS
STORE_FILE = "chroma.sqlite3"  # what makes a directory a Chroma store
PAGE = 500


def tag_untagged(collection: Any, org_id: str, *, apply: bool) -> dict[str, int]:
    """Tag every entry without an org_id. Returns counts; writes only if apply."""
    total, untagged_ids, untagged_metas = 0, [], []
    offset = 0
    while True:
        page = collection.get(include=["metadatas"], limit=PAGE, offset=offset)
        ids = page["ids"]
        if not ids:
            break
        for entry_id, meta in zip(ids, page["metadatas"], strict=True):
            total += 1
            meta = dict(meta or {})
            if not meta.get("org_id"):
                untagged_ids.append(entry_id)
                untagged_metas.append({**meta, "org_id": org_id})
        offset += len(ids)

    if apply and untagged_ids:
        for start in range(0, len(untagged_ids), PAGE):
            collection.update(
                ids=untagged_ids[start : start + PAGE],
                metadatas=untagged_metas[start : start + PAGE],
            )
    return {
        "total": total,
        "untagged": len(untagged_ids),
        "tagged": len(untagged_ids) if apply else 0,
    }


def main(argv: list[str] | None = None) -> dict[str, int]:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--path",
        default=settings.chroma_path,
        help="Chroma directory (default: CHROMA_PATH)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="write the tags (default: dry run)"
    )
    args = parser.parse_args(argv)

    guard_chroma_path(args.path, under_pytest="pytest" in sys.modules)

    # Opening a client creates the directory and an empty store, so check
    # first: a path with no store is reported, never left with a new one.
    nothing = {"total": 0, "untagged": 0, "tagged": 0}
    if not (Path(args.path) / STORE_FILE).is_file():
        print(f"no Chroma store at {args.path}; nothing to do")
        return nothing

    import chromadb

    client = chromadb.PersistentClient(path=args.path)
    names = {c.name for c in client.list_collections()}
    if PAST_EVALUATIONS not in names:
        print(f"no {PAST_EVALUATIONS} collection at {args.path}; nothing to do")
        return nothing

    org_id = str(settings.default_org_id)
    counts = tag_untagged(
        client.get_collection(PAST_EVALUATIONS), org_id, apply=args.apply
    )
    action = "tagged" if args.apply else "would tag (dry run; pass --apply)"
    print(
        f"{PAST_EVALUATIONS} at {args.path}: {counts['total']} entries, "
        f"{counts['untagged']} without org_id; {action} with {org_id}"
    )
    return counts


if __name__ == "__main__":
    main()
