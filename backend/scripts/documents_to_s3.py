# backend/scripts/documents_to_s3.py

"""
Copy vendor documents uploaded before the objects service (ADR 0050) from
the local folder (DOCUMENT_STORAGE_DIR) into the S3 bucket, under the same
keys, so documents stored on disk stay readable once DOCUMENT_STORAGE=s3.

    python -m scripts.documents_to_s3           (make documents-to-s3)

Safe to run again: a key already in the bucket is left alone. The local
files are kept; delete the folder once the copy is checked.
"""

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

from app.services import storage
from app.settings import settings


async def main() -> int:
    if settings.document_storage != "s3":
        print("DOCUMENT_STORAGE is not s3: nothing to copy to", file=sys.stderr)
        return 1
    root = Path(settings.document_storage_dir)
    if not root.is_dir():
        print(f"{root}: no local documents")
        return 0
    bucket = storage._s3()
    copied = kept = 0
    for path in sorted(root.rglob("*.pdf")):
        key = path.relative_to(root).as_posix()
        if key.startswith("."):  # the upload staging folder
            continue
        try:
            await bucket.read(key)
            kept += 1
            continue
        except storage.Missing:
            pass
        # put() moves its source: hand it a copy, keep the original
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / path.name
            shutil.copyfile(path, copy)
            await bucket.put(copy, key)
        copied += 1
    print(f"copied {copied}, already in the bucket {kept}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
