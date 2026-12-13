# Review: PR #32, `phase-5/vendor-documents`

- **Reviewed:** 2026-12-13, at `39a9dc6` (after `gh pr update-branch 32` merged #49 from main)
- **Scope:** `git diff origin/main...HEAD` (51 files, +4452/−19)
- **Ran:** `make check` (lint, typecheck, 759 backend + 55 frontend tests: green);
  `make test-postgres` on `pgvector/pgvector:1.0.0-pg16` (22 passed, none skipped);
  short probes against the real code for the findings marked *verified*.

**Verdict: CHANGES_REQUIRED.** 2 blocker · 2 major · 7 minor · 5 nit

**Update 2026-12-13:** B1, B2, M1 and M2 are fixed on this branch (see the
status line under each). No blocker or major finding is open; the 7 minor
findings and 5 nits are. The fixes were written as part of this review, so
they should get an independent look before the verdict changes to APPROVED.

---

## Blockers

### B1. Upload size is not enforced while streaming, and an invalid token doesn't stop the upload  *(verified)*

`backend/app/api/engagements.py:356-377` (`file: Annotated[UploadFile, File()]` at :360, `_read_limited` at :336-347)

FastAPI parses the whole multipart body before the handler runs. Starlette 1.10
caps only non-file parts (`formparsers.py`, `max_part_size`). File parts are
spooled to a `SpooledTemporaryFile`, which moves to disk after 1 MiB and has no
size limit. So:

- `_read_limited` reads a file that has already been fully received. The 413
  comes after the server has stored every byte in a temp file.
- `_engagement_for_token` (:370) also runs only after that. **Anyone, with no
  valid token,** can send a request of any size to
  `POST /api/v1/portal/anything/documents` and fill the temp disk.
- After the check, the accepted file is also held in memory (`b"".join`, up to
  25 MiB per request) and written with a blocking `path.write_bytes` on the
  event loop (:407).

**Fix:** reject on `Content-Length > MAX_UPLOAD_BYTES + small overhead` before
parsing, and check the token before reading the body. Then stream the body
yourself (`request.stream()` with `python_multipart.MultipartParser`, or a
small ASGI middleware for this route that counts bytes and aborts with 413),
writing chunks to a temp file in `DOCUMENT_STORAGE_DIR`. Hash while
streaming, check the magic bytes on the first chunk, then `os.replace` into
the storage key. Add tests: an oversize upload with an **invalid** token gets
404 or 413 without spooling (assert the temp dir stays empty), and an
oversize upload with no `Content-Length` (chunked) gets 413.

**Status: fixed.** `app/api/uploads.py` streams the body with
`python_multipart.MultipartParser`, after the token check. The handler
commits first, so a slow upload doesn't hold a DB connection. A declared
`Content-Length` over the limit is refused unread, and the file and the
whole body are counted as they arrive. The part's content type and the
magic bytes are checked on the first bytes. Chunks go to a temp file under
`DOCUMENT_STORAGE_DIR/.incoming`, hashed on the way, and are moved into
place with `os.replace`. Tests in `tests/test_engagements.py` count the
bytes the server pulls: zero for a bad token or a declared oversize
upload, and at most the limit plus one chunk for a chunked oversize
upload. Nine of them fail against the old endpoint.

### B2. Citation check verifies the quote but not the value, so a wrong date can still earn `VERIFIED_DOCUMENT`  *(verified)*

`backend/app/services/documents/citations.py:34-48`, used by
`backend/app/services/documents/assessment.py:103-153`

`verify_citation` only checks that the quote text appears on a page. It never
checks that the extracted `value` matches the quote. Against the committed
`soc2_stale` fixture (period ended 2024-09-30, honestly `UNVERIFIED_DOCUMENT`),
assessed on 2026-12-13:

| Model output | Tier |
| --- | --- |
| honest extraction | `UNVERIFIED_DOCUMENT` (`stale_period`) |
| `period_end.value = "2026-09-30"`, original quote kept | **`VERIFIED_DOCUMENT`**, no reasons |
| `period_end.value = "2026-09-30"`, `quote = "2"` | **`VERIFIED_DOCUMENT`** |

A hallucination or an injection that evades the regex detector is enough. The
module docstring's guarantee ("it can't invent a quote that survives this
check") holds, but the value is never tied to the quote, and the tier decision
depends on the value. The same gap affects `report_type`, `opinion`,
`bridge_letter.covers_through` and the ISO `expiry_date`.

**Fix:** for each deciding fact, parse the value back out of the verified quote
in code. For dates, match the ISO, `September 30, 2024` and `30 September 2024`
forms. For `report_type`, `Type 2`/`Type II`. For `opinion`, the opinion
wording or its absence ("except for", "adverse", "do not express"). Mark the
citation unverified when they disagree. Also require a minimum quote length
(for example 12 characters after normalising). Add the three cases in the table
above as tests, for SOC 2 and ISO.

**Status: fixed.** `citations.verify_field` reads the value back out of
the quote for `report_type`, `opinion`, `period_start`/`period_end`,
`issue_date`/`expiry_date` and `bridge_letter.covers_through`:

- An end date must be the latest date in its quote, and a start date the
  earliest.
- An `unqualified` opinion also needs a document with no qualified,
  adverse or disclaimed opinion heading anywhere.
- Quotes must be at least 12 characters.
- An unverified citation carries an `unverified_reason`.

The new tests in `tests/test_documents_parser.py` include the three cases
in the table, and all of them fail against the old code.

---

## Major

### M1. Invite tokens are written to logs and trace spans  *(verified)*

- `backend/main_api.py:95`: the `http.request` log line records
  `path=request.url.path`, so it contains `/api/v1/portal/<token>`.
- `backend/app/telemetry.py:57-62`: the FastAPI server span gets the raw
  token in `http.target` and `http.url`. The span *name* uses the route
  template and is fine.
- `backend/Dockerfile:34`: uvicorn's default access log also prints the path.

The token is the vendor's only credential (ADR 0005), and a live link stays
valid for up to 90 days. Anyone with log or Grafana access can upload as the
vendor. (SQLAlchemy spans are fine: there are no parameter values, and the
query uses the hash anyway.)

**Fix, best option:** take the token out of the URL. Put it in the link's
fragment (`/portal#<token>`, which browsers never send), and have the portal
send it as a header (`Authorization: Invite <token>`). The server routes
become `/portal` and `/portal/documents`. **Smaller option:** log the route
template (`request.scope["route"].path`) instead of the path. Add a
`server_request_hook` that overwrites `http.target`/`http.url`/`url.path`
with a redacted path. Run uvicorn with `--no-access-log`, or add a redacting
filter. Either way, add a test that uses an in-memory span exporter and a log
capture, and asserts the token appears in neither.

**Status: fixed (the first option).** The invite link is now
`<frontend>/portal#<token>`, and the portal routes are `GET /api/v1/portal`
and `POST /api/v1/portal/documents`, with the token in
`Authorization: Invite <token>`. A missing or malformed header is a 404. The
old token-in-path routes are gone. New tests in `tests/test_engagements.py`
send portal requests through the real request log and through an
instrumented app with an in-memory span exporter. They assert the requests
were logged and traced with their paths, and that the token is in neither.
The decision is recorded in ADR 0005.

### M2. A bridge letter of any length turns a stale SOC 2 into `VERIFIED_DOCUMENT`

`backend/app/services/documents/assessment.py:103-137`; blessed by
`backend/tests/test_documents_parser.py:308` (`test_bridge_letter_covers_a_stale_period`)

`covered_until = max(period_end, bridge_through)` has no limit on the gap. The
test accepts a period that ended 2024-09-30 with a bridge letter through
2026-06-30: 21 months covered only by management's own unaudited statement. In
practice a bridge letter covers a gap of a few months until the next report is
out. It doesn't replace a missing year of testing.
`IMPLEMENTATION_PLAN.md:417` says only "a gap covered by a bridge letter".

**Fix:** decide the rule and record it in ADR 0005. For example: the period
must have ended within 12 months **plus** a maximum bridge window (such as 3
months), and the bridge letter must start at `period_end` and cover up to
`today − N` days. Change the test to expect `UNVERIFIED_DOCUMENT` with a new
reason code (for example `bridge_too_long`), and add boundary tests.

**Status: fixed.** A bridge letter counts only up to 3 calendar months after
the period ended (`MAX_BRIDGE_MONTHS`, month ends kept: 30 September to
31 December), must not end before the period does, and must not run into the
future. A longer one doesn't count, and the report gets `bridge_too_long`
alongside `stale_period`. The rule is recorded in ADR 0005. The 21-month test
now expects `UNVERIFIED_DOCUMENT`, and new tests cover the boundary
(31 December counts, 1 January doesn't), a bridge ending before the period,
a long bridge on a report that's fresh anyway, and `add_months` across leap
years.

---

## Minor

### m1. A non-UUID engagement id gives 500 on Postgres, not 404  *(verified)*

`backend/app/api/engagements.py:296-311` (`engagement_id: str`)

The columns are `Uuid(as_uuid=False)`. On asyncpg the string is passed through
as is, and `'abc'` raises `asyncpg.exceptions.DataError` (checked against the
running pgvector 1.0.0 container), which becomes a 500. The engagement tests
run only on SQLite, so they don't catch it. **Fix:** type the path parameter as
`uuid.UUID` (malformed ids then get 422 before any query), or catch it and
return 404. Run the engagement tests against Postgres too (with the same
`TEST_POSTGRES_URL` switch the migration tests use).

### m2. Duplicate upload: race, and a failed parse can't be retried

`backend/app/api/engagements.py:379-392`

Deduplication is a select and then an insert, with no unique constraint, so
two identical uploads at the same time both get stored and parsed. A duplicate
of a document whose parse **failed** (a rate limit, say) returns the failed row
with 200, so the vendor can never trigger a new parse. **Fix:** add
`UniqueConstraint("engagement_id", "sha256")` in 0002 (not merged yet, so it
can still change). On `IntegrityError`, return the existing row. When the
existing row is `failed`, reset it to `pending` and queue the parse again.

### m3. Parse can hang or stay stuck in `pending`/`parsing`

`backend/app/services/documents/pipeline.py:123-147`

There's no timeout around `extract_pages` (a thread) or the LLM call, and no
page cap. A restart mid-parse leaves rows in `pending`/`parsing` forever (the
same gap as the strict xfail in `tests/test_api.py:457`). **Fix:** wrap
`analyse` in `asyncio.wait_for`, cap the page count (for example 300), and on
startup mark old `pending`/`parsing` rows as `failed` with a retryable message.

### m4. "12 months" is 365 days

`backend/app/services/documents/assessment.py:30,126`

Across a 29 February, a period that ended exactly 12 months ago (2027-03-31 →
2028-03-31, 366 days) is marked stale. The boundary test only covers a span
with no leap day. **Fix:** compare against the same date one year earlier
(29 Feb → 28 Feb), and add a test that spans 2028-02-29.

### m5. ADR 0005 doesn't record the evidence-tier rules

`docs/adr/0005-vendor-document-onboarding.md:52-54`

The ADR says only "an evidence tier". The rules live in the `assessment.py`
docstring, which cites a "spec decisions log" that isn't in the repo. The code
is consistent with `IMPLEMENTATION_PLAN.md:417-420` (Type 2, unqualified,
12 months, bridge letter; ISO CORROBORATED when there's no public lookup).
But there's nothing in the ADR to check the 365-day window, the bridge rule
(M2), ISO validity on the expiry day, or the injection downgrade against.
**Fix:** add a "Tier rules" section to ADR 0005.

### m6. With the flag on, the client side is open to anyone

`backend/app/api/engagements.py:246-320`, `backend/main_api.py:126-131`

The ADR accepts this until Phase 1. But one env var exposes, without a login,
every engagement, the extracted report contents, and invite reissue, which
hands out a fresh vendor link. **Fix:** a settings validator that refuses
`ENABLE_VENDOR_PORTAL=true` unless `OTEL_ENVIRONMENT=local` (or an explicit
`ALLOW_UNAUTHENTICATED_PORTAL`), plus a line in `.env.example`.

### m7. The injection detector matches only plain ASCII phrasing

`backend/app/services/documents/injection.py:12-21`

Zero-width characters, homoglyphs, full-width `＜vendor_content` or a
paraphrase get past every pattern. The tier is decided in code, so this is
defence in depth. But once B2 is fixed, this is what stops a document from
steering the extraction. **Fix:** NFKC-normalise the text and strip
zero-width/format characters (Unicode category `Cf`) in `text._tidy`, before
classifying, fencing and detection. Apply the same normalisation in
`extraction._defuse`.

---

## Nits

- **n1.** `engagements.py:123-134`: `invite_url` points to a frontend
  `/portal/...` page that doesn't exist yet (task 6). Don't send links to
  vendors until it does.
- **n2.** PR description: only task 1 is ticked, though tasks 2 and 3 are
  in this diff. The title mentions questionnaire autofill, which isn't here
  (only the table is).
- **n3.** `pipeline.py:111,127`: the background task loads the document by
  id with no `org_id`. That's safe now, but under Phase 1 row-level security
  the session needs `app.org_id`. Pass `org_id` into `parse_document`.
- **n4.** `engagements.py:350-353`: `_display_filename` keeps control and
  bidi-override characters (for example `‮`). Strip `Cc`/`Cf` characters
  so a filename can't display as something else.
- **n5.** `0002_vendor_onboarding.py`: there's no index on
  `questionnaire_answers.source_document_id`, which the `SET NULL` cascade
  scans.

**Pre-existing, not counted:** `.github/workflows/ci.yml:41` runs the migration
tests on `pgvector/pgvector:0.8.6-pg16`, while `docker-compose.yml` uses
`1.0.0-pg16`. The comment there says "same as docker-compose.yml". I checked
1.0.0 locally (above), but CI doesn't test it.

---

## Test gaps (to add alongside the fixes)

- Token absent from logs and spans (M1).
- Oversize or chunked upload with an invalid token (B1).
- Value-vs-quote mismatch and a minimal quote (B2).
- Engagement API on Postgres: a malformed id (m1).
- Concurrent duplicate upload, and a duplicate of a failed document (m2).
- Leap-year boundary (m4).

---

## Checked and clean

**Invite tokens**
- `secrets.token_urlsafe(32)` (256 bits). Only the SHA-256 is stored, under a
  unique constraint.
- The token or hash never appears in list or detail responses (tested).
- Reissuing invalidates the old link (tested).
- Expiry is checked with `<=`. Expired, closed, unknown and other-org tokens
  all return the same 404 body.
- Lookup is a database equality on the SHA-256 of a 256-bit secret, so a
  timing difference reveals nothing usable: `hmac.compare_digest` isn't
  needed here.
- `expires_in_days` must be 1 to 90, and more than 30 needs
  `acknowledge_long_expiry` (tested on create and reissue).

**Upload handling (apart from B1)**
- Both the declared content type and the `%PDF-` magic bytes are checked.
  Empty files are rejected. On a 415 nothing is stored or queued.
- The client's filename is never used in a path. The storage key is
  `{org_id}/{engagement_id}/{uuid}.pdf`.
- The parser resolves the path and refuses keys outside storage (tested with
  `../`).
- If the commit fails, the file is removed.
- `document_storage/` is git- and docker-ignored, and on a named volume in
  compose.

**Tenant isolation**
- Every query in `engagements.py` filters by `org_id`.
- `org_id` comes only from `current_org_id()`. `extra="forbid"` rejects
  `org_id` in the body (tested on create and reissue).
- Every new table has `org_id NOT NULL` and an `(org_id, created_at)` index.
- Cross-tenant 404 tests cover every tenant-scoped endpoint, including rows
  planted under another org.

**`ENABLE_VENDOR_PORTAL`**
- Off by default.
- With it off, all six routes return 404, and the core routes
  (`/evaluate`, `/jobs/{id}`) stay registered (tested).
- Nothing else depends on the router.

**Prompt-injection fencing**
- The text sits in a `<vendor_content>` fence, and open or close tags inside
  the document are defused (tested).
- The `source` label is sanitised.
- The prompts are versioned and say the content is data.
- Structured output uses `json_schema`, and extra keys such as an
  `evidence_tier` are dropped (tested).
- The model never sets the tier.

**SOC 2 and ISO rules (apart from B2, M2, m4)**
- The SOC 2 rules match `IMPLEMENTATION_PLAN.md:417`: Type 2 required,
  unqualified opinion required, and qualified, adverse and disclaimer opinions
  flagged as `modified_opinion`.
- A period ending in the future is rejected, and so is a bridge letter dated
  in the future.
- A bridge letter only counts when its quote is verified.
- ISO certificates are CORROBORATED while valid (including on the expiry
  day), EXPIRED after it, and UNVERIFIED when the dates are unquoted,
  inconsistent or in the future.
- Suspicious text downgrades both kinds.

**Background-task failure paths**
- Every exception is caught, and only known errors show their message (the
  provider's error text is hidden, tested).
- A database outage while recording the failure is survived (tested).
- An earlier error is cleared on success, and an unknown id does nothing.

**pypdf 7**
- 7.3.1 (already pinned on main).
- `PdfReader`, `is_encrypted`, `pages` and `extract_text` work unchanged: the
  real fixture PDFs parse in tests.
- Encrypted, broken and text-less PDFs map to `DocumentTextError`.
- pypdf 7's per-stream decompression limits (75 MB) apply.

**Migration 0002**
- The head schema is identical to `create_all` of the models (tested).
- Downgrade to 0001 drops only the three new tables.
- Upgrade, check and downgrade pass on pgvector 1.0.0 (`make test-postgres`:
  22 passed).

**Test quality**
- The engagement tests run the real app in process, with a real database and
  real files. Only the parser is stubbed.
- The parser tests use real generated PDFs, and the fixtures are checked
  against the generator and marked synthetic. Only the LLM is faked, which
  suits an offline suite.

**CLAUDE.md**
- Conventional commits, and no AI attribution in commits.
- `make check` is green.
- No secrets (`.env.example` only).
- Prompts are in `app/prompts/` and versioned.
- The PR notes that `make eval-smoke` doesn't exist yet.
- The design is recorded in ADR 0005.
- The scope is limited to the task.
