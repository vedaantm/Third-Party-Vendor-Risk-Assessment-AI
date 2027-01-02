"""The advisories `make audit` ignores must be documented, one row each.

docs/security/audit-exceptions.md says why each ignored ID cannot be
reached; the Makefile's PIP_AUDIT_IGNORE and that table must list the same
IDs (none at present). It reads files and does not import the app.
"""

import pathlib
import re

BACKEND = pathlib.Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
MAKEFILE = REPO / "Makefile"
EXCEPTIONS_DOC = REPO / "docs" / "security" / "audit-exceptions.md"


def test_ignored_ids_match_the_exceptions_table():
    ignored = set(
        re.findall(r"--ignore-vuln (\S+)", MAKEFILE.read_text(encoding="utf-8"))
    )
    rows = re.findall(
        r"^\| [^|]+ \| (\S+) \|",
        EXCEPTIONS_DOC.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    documented = {row for row in rows if row not in {"ID", "---"}}
    assert ignored == documented
