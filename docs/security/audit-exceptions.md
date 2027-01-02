# Audit exceptions

`make audit` (pip-audit) ignores the advisories below through
`PIP_AUDIT_IGNORE` in the Makefile. Every ignored ID has one row here, and
`backend/tests/test_audit_exceptions.py` fails if this table and the Makefile
list differ, or if the code stops matching a "why it's not reachable" claim.

Add an ID only when it has no fixed release and its vulnerable code is not
reachable from VendorIQ. Remove it as soon as one of those stops being true.

| Package | ID | Why it's not reachable | Review by | Remove when |
|---|---|---|---|---|

None at present. The four ChromaDB advisories (PYSEC-2026-311, -3813,
-3814, -3815) and the four orjson ones (PYSEC-2026-4403 to -4406) were
removed with Chroma itself, which was the only thing that installed orjson
(ADR 0050); `make audit` finds nothing without them.
