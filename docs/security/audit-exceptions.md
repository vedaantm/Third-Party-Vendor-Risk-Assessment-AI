# Audit exceptions

`make audit` (pip-audit) ignores the advisories below through
`PIP_AUDIT_IGNORE` in the Makefile. Every ignored ID has one row here, and
`backend/tests/test_audit_exceptions.py` fails if this table and the Makefile
list differ, or if the code stops matching a "why it's not reachable" claim.

Add an ID only when it has no fixed release and its vulnerable code is not
reachable from VendorIQ. Remove it as soon as one of those stops being true.

| Package | ID | Why it's not reachable | Review by | Remove when |
|---|---|---|---|---|
| chromadb | PYSEC-2026-311 | Pre-auth code injection in the Chroma HTTP server (malicious model repository with `trust_remote_code`). VendorIQ embeds Chroma in-process with `chromadb.PersistentClient` and never runs that server. | 2027-01-12 | A fixed chromadb ships, or Phase 4 removes Chroma. |
| chromadb | PYSEC-2026-3813 | Missing tenant authorisation in the Chroma HTTP server. Not reachable for the same reason: no Chroma server runs. | 2027-01-12 | A fixed chromadb ships, or Phase 4 removes Chroma. |
| chromadb | PYSEC-2026-3814 | Authenticated code injection in the Chroma HTTP server (`trust_remote_code`). Not reachable for the same reason: no Chroma server runs. | 2027-01-12 | A fixed chromadb ships, or Phase 4 removes Chroma. |
| chromadb | PYSEC-2026-3815 | `SimpleRBACAuthorizationProvider`, a Chroma server auth provider, ignores the resource a permission applies to. VendorIQ runs no Chroma server and configures no auth provider. | 2027-01-12 | A fixed chromadb ships, or Phase 4 removes Chroma. |
| orjson | PYSEC-2026-4403 | Key-hash collision in `orjson.loads`. The app never imports orjson. chromadb calls orjson only in its HTTP client and server, and VendorIQ uses `chromadb.PersistentClient` in-process. langsmith calls it only when tracing is on, and tracing is off. | 2027-01-12 | A fixed orjson ships (Dependabot will propose it). |
| orjson | PYSEC-2026-4404 | Heap overflow in `orjson.dumps` (lists and tuples). Not reachable for the same reason as PYSEC-2026-4403. | 2027-01-12 | A fixed orjson ships (Dependabot will propose it). |
| orjson | PYSEC-2026-4405 | Use of a released `memoryview` in `orjson.loads`. Not reachable for the same reason as PYSEC-2026-4403. | 2027-01-12 | A fixed orjson ships (Dependabot will propose it). |
| orjson | PYSEC-2026-4406 | Heap overflow in `orjson.dumps` (nested arrays). Not reachable for the same reason as PYSEC-2026-4403. | 2027-01-12 | A fixed orjson ships (Dependabot will propose it). |

## What keeps the claims true

`backend/tests/test_audit_exceptions.py` checks that:

- `app/services/rag_service.py` opens Chroma with `chromadb.PersistentClient`,
  and no backend code uses `HttpClient`, `AsyncHttpClient` or `CloudClient`;
- no backend code imports orjson or langsmith;
- `Settings` has no LangSmith, LangChain or tracing field, and no committed
  config (`docker-compose.yml`, `backend/.env.example`, `backend/Dockerfile`,
  the CI workflows) sets a LangSmith or LangChain tracing variable.

The local `backend/.env` is not committed, so no test can see it. docker
compose loads it into the backend container, so it must not set
`LANGSMITH_TRACING` or `LANGCHAIN_TRACING_V2` while the orjson ignores stand.
