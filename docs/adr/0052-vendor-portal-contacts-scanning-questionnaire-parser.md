# ADR 0052: Vendor contacts, malware scanning, direct uploads, the questionnaire, and the SOC 2 and ISO checks

- **Status:** accepted
- **Date:** 2027-01-02
- **Phase:** 5, items 1–3
- **Builds on:** ADR 0005 (the portal and invite links), 0013 (OpenFGA),
  0050 (object storage), 0012 (row-level security), 0016 (the audit chain)

## Context

Phase 0 had already built much of items 1–3: the portal with invite
links, streamed PDF uploads, the SOC 2 and ISO 27001 extraction with
cited fields, the quote checks, and the evidence-tier rules. ADR 0005
left these out:

- **Signed-in vendor contacts.** The plan wants a Keycloak user with the
  `vendor_contact` role, limited to one vendor relationship. So far there
  were only invite links.
- **Malware scanning, and uploads that don't pass through the API.**
  There was no ClamAV yet, and every byte went through an API process.
- **The questionnaire.** The `questionnaire_answers` table existed, but
  there were no questions and no API.
- **pdfplumber and SOC 2 sections.** The plan names pdfplumber; the code
  used pypdf. It also wants reports split into sections, and an eval set
  of synthetic reports.
- **ISO public lookups.** The plan wants a certificate linked to a public
  register where one exists, and CORROBORATED otherwise.

## Decision

**Vendor contacts.**
- An analyst posts an email to `POST /engagements/{id}/contacts`. The
  backend uses Keycloak's admin API, as the confidential client
  `vendoriq-admin`. Its service account holds only `manage-users`,
  `view-users` and `view-realm`, through explicit scope mappings (full
  scope off).
- The backend finds or creates the user:
  - it is enabled, and the client's org goes in the `org_id` attribute,
    which becomes the token's `org_id` claim;
  - it gets the realm role `vendor_contact`;
  - Keycloak sends its set-password email, which leads back to `/portal`.
- It never takes over an account. An existing user with any VendorIQ org
  role is refused, and so is a contact of another org. Every conflict
  gets the same 409 text, so one org can't learn who another org works
  with.
- Which engagement a contact may answer for lives in the database, not in
  Keycloak. The new table `engagement_contacts` is tenant-owned and under
  row-level security. A partial unique index allows one active row per
  Keycloak user, which enforces "one vendor relationship".
- The portal accepts `Authorization: Bearer <token>` as well as
  `Invite <token>`. For a bearer token:
  - the token must be valid and carry `vendor_contact`;
  - `vendoriq_engagement_for_contact(sub)`, a narrow SECURITY DEFINER
    function like the invite lookup, finds the active row;
  - the row's org must equal the token's `org_id`, and that org is entered;
  - OpenFGA checks `can_answer_questionnaire` on
    `vendor_relationship:<engagement>`, with the row sent as a contextual
    tuple (`user:<sub> vendor_contact …`).
- Nothing is stored in OpenFGA. It still runs in memory, and the database
  stays the one source of truth, as with roles (ADR 0013).
- Every portal refusal is a 404, a bad token included. A contact's token
  has no org role, so every client route refuses it with 403.
- Revoking takes effect at once, because the portal reads the row on
  every request. The Keycloak role is then removed and the user's
  sessions ended, best effort.
- Keycloak 26.8.2 made the admin API check the `kc-admin-api` scope and
  audience. The client has that scope as a default; without it every
  call was a 401 (found against a real Keycloak).
- In development the emails go to a Mailpit container (UI on
  `127.0.0.1:8025`). The realm import reads the client secret and the
  SMTP host from the environment (`${VAR:default}`).

**Malware scanning (fail closed).**
- Every file is sent to clamd over INSTREAM on TCP before anything is
  kept, whether it came as a multipart upload or straight to the bucket.
- An infected file is refused with 422 and audited
  (`document.malware_detected`, with the signature).
- If the scan can't run (clamd down, too slow, an ERROR reply), the upload
  is refused with 503. A file nobody scanned is never kept.
- `MALWARE_SCAN=off` exists only for tests and machines with no clamd.
- The compose service is `clamav/clamav-debian:1.5`, because the plain
  image has no arm64 build. Its signatures are kept in a volume.
- `/readyz` reports ClamAV but doesn't require it: without it uploads fail
  and everything else works.
- ClamAV is GPL-2.0. It runs as its own program, and the backend only
  speaks its socket protocol.

**Direct uploads (S3 only).**
- `POST /portal/documents/upload-url` returns a presigned POST for one
  server-made key, `incoming/<org>/<engagement>/<uuid>.pdf`. The signed
  policy itself limits the content type and the size (1 byte to
  `MAX_UPLOAD_BYTES`).
- `…/uploads/{id}/complete` reads the object back and checks its size,
  the `%PDF-` magic bytes and its sha256. Then it scans it and registers
  it exactly like a multipart upload, duplicates and reparse included.
  The incoming object is then deleted.
- An upload id is only ever a canonical UUID, and the key is built from
  the caller's own engagement, so another engagement's upload is a 404.
- `S3_PUBLIC_ENDPOINT_URL` signs for the browser's view of the bucket.
- `scripts/direct_uploads.py` runs at every start. It sets a CORS rule
  allowing POST from `CORS_ALLOW_ORIGINS` only, and removes incoming
  objects older than 24 hours.
- If the bucket can't be used (local storage, no CORS, a network error),
  the portal page falls back to the multipart upload. The checks are the
  same either way.

**The questionnaire.**
- 42 questions in 11 sections, in the style of the CSA CAIQ but in our
  own words (the CAIQ text is not copied).
- The questions are a JSON Schema (`app/questionnaires/vendoriq_security_v1.json`).
  Each question is one property, and each answer is
  `{answer: yes|no|not_applicable, comment}`. The `jsonschema` library
  validates both sides' answers against that file, so there is one
  contract.
- Statuses: `suggested` (autofill), `answered` (the vendor), and
  `accepted` or `edited` (the client's review). Migration 0014 adds
  `answered`, `reviewed_by` and `reviewed_at`.
- Reviewed answers are final for the vendor: a batch that touches one is
  a 409, and nothing in it is saved. Every save and every review is
  audited, with the value before.
- **Autofill is code, not the model.** After a parse, 8 questions can be
  answered from the facts already extracted:
  - whether there is a current Type 2 report;
  - whether the opinion was unqualified;
  - a current ISO certificate;
  - subservice organisations;
  - complementary user-entity controls (CUECs);
  - the Availability criterion;
  - the Confidentiality criterion;
  - control exceptions.
- Autofill uses only a fact whose quote was verified, from a document with
  no text addressed to an AI model. It keeps the document, page and quote,
  and never overwrites an answer a person gave.

**SOC 2 parser.**
- Text comes from pdfplumber, which lays characters out by position.
  pypdf still tells an encrypted file apart.
  - On every fixture, pdfplumber verifies exactly the quotes pypdf does
    (66 verified, the same 2 not).
  - On a controls table written column by column, pypdf gives three
    separate lists, while pdfplumber gives each control, its test and its
    result on one line. So a row-level quote about an exception can now
    be checked.
- `sections.py` splits a report into its AICPA sections, in code:
  - the auditor's report, management's assertion, the system description,
    the tests of controls, and other information;
  - a heading is a "Section N" line, or a line that starts with the
    section's name, so a cover title that only mentions "Description of
    Its System" is not a heading.
  The map is stored with the parse.
- When a report is too long to send whole, the model now reads the front
  matter, the opinion, the assertion and the test results first, then the
  rest. Before, the cut simply dropped the end, which is where the
  exceptions are. Kept pages go in page order under their own numbers,
  with one line naming the pages left out.
- **Elided quotes.** The eval showed the model shortens long quotes with
  "…", so 3 of 10 clean reports lost their top tier.
  - An elided quote now counts only if every piece is on one page, in
    order, with at most 200 characters between two pieces.
  - The stored quote then becomes the page's own full text (the model's
    version is kept as `model_quote`), and every later check reads that
    text.
  - So an ellipsis can't hide an "except for". A test checks that a
    qualified opinion quoted around its "except for" still fails.
- **The eval set** is `tests/eval/documents_eval.py`, run with
  `make eval-documents`:
  - ten synthetic reports, built in memory, with ground truth;
  - they cover Type 1, qualified and adverse opinions, a stale period, a
    bridge letter that covers the gap, one that runs too long, a
    column-ordered exceptions table, a long description before the
    tests, and day-month-year dates;
  - each goes through the production parse, replayed from its own
    response cache and recorded classifier verdicts, so it needs no key;
  - it is part of the PR eval gate: a wrong tier, or any field under 90%,
    fails.

**ISO certificates.**
- No register offers a free API, so VendorIQ links them instead, with the
  certificate number to search for:
  - IAF CertSearch always;
  - UKAS CertCheck when UKAS accredits;
  - BSI, DNV or Amtivo when they certify.
  Each URL was checked by hand.
- The certificate stays CORROBORATED. An analyst records what they found
  (`POST …/documents/{id}/registry-check`):
  - `confirmed` gives VERIFIED_REGISTRY, and only for a certificate the
    parse found current and clean;
  - `not_found` gives UNVERIFIED_DOCUMENT;
  - both are audited, and the check is stored on the document.

## Measured

- **The parser eval** (10 reports, Groq `openai/gpt-oss-120b`, judged as
  of 2027-01-02): tier, report type, opinion, both period dates, auditor,
  exceptions, subservice count, CUECs and bridge date are all 100%, and
  99% of citations verified.
  - Before the elided-quote fix, tier was 70%.
  - Before the qualified report was made consistent, exceptions were 90%:
    it said "no exceptions" but qualified on an access review.
- **Against real services** (throwaway Keycloak 26.8.4, Mailpit and
  ClamAV 1.5):
  - a contact is created, found again and refused for another org;
  - the set-password email arrives, and revoking works;
  - EICAR is FOUND, a clean fixture is OK, and a 25 MiB file scans within
    clamd's default stream limit.
- **Presigned POST on SeaweedFS:** a small file is accepted (204), one
  over the size limit is refused (400), and the preflight returns
  Access-Control-Allow-Origin.

## Consequences

- The running stack's Keycloak volume already holds the realm, so the
  new client and the SMTP settings appear only after a fresh import:
  `docker compose rm -sf keycloak && docker volume rm <project>_keycloak_data`.
- `manage-users` lets the service account manage any user in the realm.
  The code only creates contacts and refuses everyone else, and the secret
  stays on the server. Keycloak's fine-grained admin permissions would
  narrow this, and are noted for Phase 7.
- The first start of the clamav container downloads its signatures,
  which takes minutes. Until then uploads get 503.
- Abandoned direct uploads wait up to 24 hours plus the time to the next
  start before the sweep removes them. In the cloud the sweep becomes a
  scheduled task, as audit-verify will.
- Nothing limits how many upload forms one invite can request. Each one
  is limited in size and swept, and a per-engagement cap is noted for
  Phase 6.
