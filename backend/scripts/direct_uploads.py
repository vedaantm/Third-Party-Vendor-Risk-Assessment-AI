# backend/scripts/direct_uploads.py

"""
Prepare the bucket for direct (presigned) uploads and tidy it (ADR 0052).

    python -m scripts.direct_uploads          (the container, at start;
                                               make uploads-setup)

With DOCUMENT_STORAGE=s3 it:

  1. sets the bucket's CORS rule, so the portal page (CORS_ALLOW_ORIGINS)
     may POST a file to it and nothing else may: POST only, from those
     origins only. Without it the browser refuses the upload and the
     portal falls back to sending the file through the API;
  2. deletes what is under incoming/ and older than 24 hours: direct
     uploads that were never completed. Completed ones are removed as
     they complete.

With local storage it does nothing. A failure is logged and exits 1; the
API starts anyway (direct uploads then fall back to the API).
"""

import asyncio
import sys
from datetime import timedelta

from app.log import get_logger
from app.settings import settings

log = get_logger("scripts.direct_uploads")

INCOMING_MAX_AGE = timedelta(hours=24)
CORS_MAX_AGE_SECONDS = 600


def origins() -> list[str]:
    raw = settings.cors_allow_origins or ""
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


def cors_rule() -> dict:
    return {
        "CORSRules": [
            {
                "AllowedOrigins": origins(),
                "AllowedMethods": ["POST"],
                "AllowedHeaders": ["*"],
                "ExposeHeaders": ["ETag"],
                "MaxAgeSeconds": CORS_MAX_AGE_SECONDS,
            }
        ]
    }


async def run() -> int:
    from app.services import storage

    if settings.document_storage != "s3":
        log.info("direct_uploads.skipped", reason="local storage")
        return 0
    bucket = storage._s3()
    if origins():
        await asyncio.to_thread(
            bucket._client.put_bucket_cors,
            Bucket=bucket.bucket,
            CORSConfiguration=cors_rule(),
        )
        log.info("direct_uploads.cors_set", origins=len(origins()))
    removed = await bucket.sweep_incoming(INCOMING_MAX_AGE)
    log.info("direct_uploads.swept", removed=removed)
    return removed


def main() -> int:
    try:
        asyncio.run(run())
    except Exception as e:
        log.exception("direct_uploads.failed")
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
