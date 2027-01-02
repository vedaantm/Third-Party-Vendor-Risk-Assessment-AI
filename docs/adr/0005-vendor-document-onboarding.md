# ADR 0005: Vendor document onboarding before Phase 1

- **Status:** accepted
- **Date:** 2026-11-23
- **Phase:** 5, items 1–3 (built ahead of Phase 1)

## Context

Clients want vendors to send their SOC 2 and ISO 27001 reports through
VendorIQ, have a security questionnaire pre-filled from them, and see the
verified facts in the evaluation. In the plan this is Phase 5, and it leans on
pieces from earlier phases that don't exist yet:

- Keycloak and the `vendor_contact` role (Phase 1), which would limit an
  outside user to one vendor relationship;
- `org_id` from the verified token and row-level security (Phase 1);
- MinIO for files (Phase 4);
- ClamAV for uploads (Phase 5) and Presidio redaction (Phase 3).

Waiting for all of that would delay the feature by several phases. Building it
now without a plan for those pieces would leave tables and routes that Phase 1
has to rewrite.

## Decision

- **Invite links stand in for the `vendor_contact` role.** A client creates a
  vendor engagement and gets a link holding a random token (`secrets`, at least
  256 bits). Only the token's SHA-256 hash is stored
  (`vendor_engagements.invite_token_hash`, unique). The link expires after
  `expires_in_days` (1 to 90, chosen by the client per invite; more than 30
  needs `acknowledge_long_expiry: true`), or after `INVITE_TTL_HOURS`
  (default 7 days) when none is given. It opens exactly one engagement. A wrong or expired
  token gets 404, the same as an engagement that doesn't exist.
- **The token never travels in a URL.** The link carries it in the fragment
  (`<frontend>/portal#<token>`), which browsers don't send to any server, and
  the portal page sends it in an `Authorization` header. A token in the path
  would be written to the request log, uvicorn's access log, trace spans
  (`http.target`, `http.url`), proxy logs, browser history and Referer
  headers, and it is the vendor's only credential for up to 90 days. The
  exact contract the portal page (spec task 6) must follow is below, under
  "Vendor portal API contract".
- **Every new table is tenant-owned now.** `vendor_engagements`,
  `vendor_documents` and `questionnaire_answers` have `org_id NOT NULL` and an
  index on `(org_id, created_at)`, as Phase 1 requires. Until Phase 1, the
  server fills `org_id` from one constant, `DEFAULT_ORG_ID`. It is never read
  from a request body. Phase 1 changes only where the value comes from (the
  token instead of the setting); the schema stays the same.
  *Update (Phase 1 item 2, ADR 0008):* client routes now take `org_id` from
  the verified access token. A portal request takes it from the engagement
  that its invite token opens, since the vendor has no account.
- **UUID keys.** The new tables use `Uuid` columns, native `uuid` on Postgres,
  so Phase 1's row-level security policy
  (`org_id = current_setting('app.org_id')::uuid`) works without a type change.
- **Files go to local disk** under `DOCUMENT_STORAGE_DIR` until MinIO arrives
  (Phase 4). `vendor_documents.storage_key` is a path relative to that
  directory, so the move to MinIO keeps the key and changes the backend.
  Uploads are capped at `MAX_UPLOAD_BYTES`, and the SHA-256 of each file is
  stored.
- **No malware scan yet.** ClamAV comes with the rest of Phase 5. Until then
  the server stores files under keys it generates (never the uploaded file
  name) and never serves them back to the browser as active content. Only
  SOC 2 and ISO 27001 PDFs are parsed; other files are stored as they are.
  *Update (Phase 5, ADR 0052):* every upload is now scanned by ClamAV before
  it is kept, and the scan fails closed. Vendor contacts can also sign in
  with Keycloak instead of using an invite link.
- **Extracted text goes to Groq**, the LLM the agents already use, to read the
  report into structured facts (`vendor_documents.extracted`) and an evidence
  tier.
- **The tier is decided in code** (`services/documents/assessment.py`), from
  facts whose values are checked against their quotes
  (`services/documents/citations.py`). A SOC 2 report is `VERIFIED_DOCUMENT`
  only as a Type 2 report with an unqualified opinion whose period ended within
  the last 12 months. A **bridge letter** can extend that, but only up to
  **3 months** after the period ended (`MAX_BRIDGE_MONTHS`): it is
  management's own, unaudited statement, enough to bridge to the next report
  but not to stand in for a missing one. A longer bridge letter doesn't count,
  and the report gets the `bridge_too_long` reason.
- **Synthetic reports only.** Tests and evals use generated SOC 2 and ISO 27001
  fixtures. Real reports should not be uploaded until Phase 3 redaction exists.
- **Migration `0002_vendor_onboarding`** adds the three tables and touches no
  existing table. Its downgrade drops only those tables.

## Consequences

- Until Phase 1 the client side has no login, as today, and the vendor side is
  protected only by the invite token. *(Since Phase 1 item 2, the client side
  needs a Keycloak sign-in; see ADR 0008. The vendor side is unchanged.)* Anyone holding a live link can upload to
  that one engagement, and nothing else.
- All data belongs to one org. Phase 1 must backfill `org_id` on these tables
  if it introduces a different org id for the existing data.
- Uploaded files are on the backend's disk, so they don't survive a container
  rebuild without a volume, and can't be shared between replicas. That is
  acceptable for a single local stack and goes away with MinIO.
- Answers are unique per `(engagement_id, question_id)`, so a re-run of
  autofill updates its own `suggested` rows and leaves the client's `accepted`
  and `edited` ones alone.
- `questionnaire_answers` also has a `created_at` column. The answer rows need
  it for the `(org_id, created_at)` index that every tenant table has.

## Vendor portal API contract

The vendor portal page (spec task 6) must follow this. The server side is
`backend/app/api/engagements.py` and `backend/app/api/uploads.py`; the tests
that pin it are in `backend/tests/test_engagements.py`.

### The link and the token

- The client gets the link once, as `invite_url` in the response to
  `POST /api/v1/engagements` or `POST /api/v1/engagements/{id}/invite`:
  `<frontend origin>/portal#<token>`. The frontend origin is the first entry
  of `CORS_ALLOW_ORIGINS`. The token is 43 URL-safe characters
  (`A-Z a-z 0-9 - _`).
- On load, the page reads the token from `location.hash` (without the `#`),
  then removes it from the address bar and history straight away with
  `history.replaceState(null, "", "/portal")`.
- It keeps the token in memory, or in `sessionStorage` if a reload must
  survive. **Never** put it in `localStorage`, a cookie, a query string, a
  path, or anything logged or reported (console, analytics, error tracking).
  The page also sets `Referrer-Policy: no-referrer`.
- Every portal request carries the header **`Authorization: Invite <token>`**.
  The scheme is case-insensitive and followed by a space, then the token. The API
  allows the frontend origin with this header, preflight included.
- The portal page never sends a user's `Bearer` access token, and never asks
  the vendor to sign in. The web app's API client skips the token on
  `/portal` paths, and its sign-in gate skips `/portal` pages (ADR 0008). A
  `Bearer` header on a portal route is a 404, like any other token problem.

### Endpoints

`GET /api/v1/portal` returns 200 with the engagement the token opens:

```json
{
  "vendor_name": "...", "company_name": "...", "status": "invited",
  "invite_expires_at": "<ISO 8601>", "created_at": "<ISO 8601>",
  "documents": [
    {"id": "<uuid>", "filename": "...", "kind": "soc2|iso27001|other|unknown",
     "content_type": "application/pdf", "size_bytes": 123, "sha256": "<hex>",
     "parse_status": "pending|parsing|parsed|failed", "parse_error": null,
     "created_at": "<ISO 8601>"}
  ]
}
```

The vendor never sees the engagement id, the evidence tier or the extracted
facts.

`POST /api/v1/portal/documents` uploads one file:

- The body is `multipart/form-data`, with **exactly one part, named `file`**.
  Send a `FormData` with one entry, and let the browser set the boundary and
  `Content-Length`.
- The part's type must be `application/pdf` (or `application/x-pdf`), and
  its bytes must start with `%PDF-`.
- The file is at most `MAX_UPLOAD_BYTES` (25 MiB by default). Check the size
  in the page before sending, to save a wasted upload. The server enforces it
  as the bytes arrive either way.
- The response is a document object as above, plus `duplicate` and
  `reparse_queued`.

| Status | Meaning | What the page does |
| --- | --- | --- |
| 201 | A new file was stored; `duplicate: false`. | Add it to the list as `pending`. |
| 200 | The same file is already there; `duplicate: true`. If its parse had failed, it is parsed again (`reparse_queued: true`). | Show the existing entry, as `pending` again if it was re-queued. |
| 404 | Any token problem: missing, malformed, wrong, expired, closed engagement. | One message for all of them ("This link no longer works; ask for a new one"). Never guess which one it was. |
| 413 | Larger than the limit. | Say the limit. |
| 415 | Not a PDF (declared type or content). | Say only PDFs are accepted. |
| 422 | No `file` part, more than one file, or not multipart. | A page bug: send exactly one `file`. |
| 400 | A malformed or truncated body. | Offer a retry. |

### Parsing, as the vendor sees it

- `parse_status` goes `pending` → `parsing` → `parsed` or `failed`. The page
  polls `GET /api/v1/portal` (every few seconds while anything is `pending`
  or `parsing`) and shows `parse_error` for a failed document.
- A parse stops after `PARSE_TIMEOUT_SECONDS` (default 300). One cut off by a
  server restart is `failed`. In both cases the retry is the same action:
  **upload the same file again**, which answers 200 with
  `reparse_queued: true`.

