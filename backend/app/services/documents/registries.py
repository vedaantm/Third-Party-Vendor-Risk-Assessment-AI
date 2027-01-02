# backend/app/services/documents/registries.py
"""
Where an ISO 27001 certificate can be checked in public (Phase 5 item 3,
ADR 0052).

A certificate PDF proves nothing on its own: anyone can make one. What
counts is the issuing certification body's register, or the accreditation
body's. None of them offers a free API, so VendorIQ doesn't check them
itself: it links the registers that apply, with the certificate number to
search for, and the document stays CORROBORATED. An analyst who looks the
certificate up records what they found (POST /engagements/{id}/documents/
{doc}/registry-check): confirmed lifts it to VERIFIED_REGISTRY, not found
drops it to UNVERIFIED_DOCUMENT. Both are audited.

Every URL below was checked by hand on 2027-01-02; re-check them when
adding one. IAF CertSearch, the accreditation bodies' shared database,
applies to every certificate.
"""

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Registry:
    id: str
    name: str
    url: str
    kind: str  # "certification_body" | "accreditation_body" | "global"
    matches: re.Pattern[str] | None = None  # on the body's name, as extracted


REGISTRIES = (
    Registry(
        "bsi",
        "BSI certificate directory",
        "https://bsigroup.com/en-IE/validate-bsi-issued-certificates",
        "certification_body",
        re.compile(r"\bBSI\b|British Standards Institution", re.IGNORECASE),
    ),
    Registry(
        "dnv",
        "DNV certificate checker",
        "https://certificatechecker.dnv.com/",
        "certification_body",
        re.compile(r"\bDNV\b|Det Norske Veritas", re.IGNORECASE),
    ),
    Registry(
        "amtivo",
        "Amtivo certificate verification",
        "https://www.amtivo.com/verify-certification",
        "certification_body",
        re.compile(r"\bAmtivo\b|Certification Europe|BM TRADA", re.IGNORECASE),
    ),
    Registry(
        "ukas",
        "UKAS CertCheck",
        "https://certcheck.ukas.com/",
        "accreditation_body",
        re.compile(r"\bUKAS\b|United Kingdom Accreditation Service", re.IGNORECASE),
    ),
    Registry(
        "iaf",
        "IAF CertSearch",
        "https://www.iafcertsearch.org/",
        "global",
    ),
)
BY_ID = {r.id: r for r in REGISTRIES}


def _value(fields: dict[str, Any], name: str) -> str:
    cited = fields.get(name)
    value = cited.get("value") if isinstance(cited, dict) else None
    return value if isinstance(value, str) else ""


def lookups(fields: dict[str, Any]) -> list[dict[str, Any]]:
    """The public registers for an extracted Iso27001Certificate, most specific first."""
    bodies = {
        "certification_body": _value(fields, "certification_body"),
        "accreditation_body": _value(fields, "accreditation_body"),
    }
    number = _value(fields, "certificate_number") or None
    out = []
    for registry in REGISTRIES:
        if registry.matches is not None and not registry.matches.search(
            bodies[registry.kind]
        ):
            continue
        out.append(
            {
                "id": registry.id,
                "name": registry.name,
                "url": registry.url,
                "kind": registry.kind,
                "search_for": number,
            }
        )
    return out
