# backend/app/services/certs/patterns.py

"""
Finding certification mentions in page text, without a model (ADR 0020).

Every tracked certification has a pattern covering the ways vendors write
it ("SOC 2 Type II", "SOC2 Type 2", "ISO/IEC 27001:2022", "PCI-DSS"). The
whole page is scanned — not just its first 2,000 characters, as before —
and each hit becomes a passage: the hit with a few hundred characters
either side, overlapping hits merged. Passages are what the judge reads;
a page with no hits costs no model call at all.

A pattern match is not a claim: "we help customers achieve SOC 2" matches
too. Deciding whether the vendor itself holds it is the judge's job.
Regulations (GDPR, HIPAA, ...) are laws, not certificates: they are only
listed as disclosed, never judged.
"""

import re
from dataclasses import dataclass

_SEP = r"[\s\-:/]*"


def _soc(n: str, roman: str) -> str:
    return rf"\bSOC{_SEP}(?:{n}|{roman})\b"


def _iso(number: str) -> str:
    return rf"\bISO(?:{_SEP}IEC)?{_SEP}{number}\b"


_TYPE1 = rf"type{_SEP}(?:1|I)\b"
_TYPE2 = rf"type{_SEP}(?:2|II)\b"
_SOC2 = _soc("2", "II")

# Canonical name -> pattern. The names are the tier keys the rest of the
# system uses (meta-agent dealbreakers, the result page).
CERT_PATTERNS: dict[str, str] = {
    "SOC1": _soc("1", "I"),
    "SOC2": _SOC2,
    # A type within a few words after "SOC 2" ("SOC 2 Type I and Type II"),
    # or right before it ("Type II SOC 2")
    "SOC2_Type1": rf"{_SOC2}[^.;\n]{{0,40}}?{_TYPE1}|{_TYPE1}{_SEP}{_SOC2}",
    "SOC2_Type2": rf"{_SOC2}[^.;\n]{{0,40}}?{_TYPE2}|{_TYPE2}{_SEP}{_SOC2}",
    "SOC3": _soc("3", "III"),
    "ISO27001": _iso("27001"),
    "ISO27701": _iso("27701"),
    "ISO27017": _iso("27017"),
    "ISO27018": _iso("27018"),
    "ISO9001": _iso("9001"),
    "ISO14001": _iso("14001"),
    "ISO45001": _iso("45001"),
    "ISO13485": _iso("13485"),
    "ISO22301": _iso("22301"),
    "ISO20000": _iso("20000"),
    "ISO42001": _iso("42001"),
    "PCI_DSS": r"\bPCI[\s\-]*DSS\b|\bPCI\s+Level\s*1\b",
    "FedRAMP": r"\bFed\s?RAMP\b",
    "CSA_STAR": r"\bCSA\s+STAR\b",
    "NIST_CSF": r"\bNIST\s+(?:CSF|Cybersecurity\s+Framework)\b",
}
CERTS = tuple(CERT_PATTERNS)

REGULATION_PATTERNS: dict[str, str] = {
    "GDPR": r"\bGDPR\b|\bGeneral\s+Data\s+Protection\s+Regulation\b",
    "CCPA": r"\bCCPA\b|\bCPRA\b|\bCalifornia\s+Consumer\s+Privacy\s+Act\b",
    "HIPAA": r"\bHIPAA\b",
    "SOX": r"\bSarbanes[\s\-]+Oxley\b|\bSOX\b",
    "FCPA": r"\bFCPA\b|\bForeign\s+Corrupt\s+Practices\s+Act\b",
}

_CERT_RE = {name: re.compile(p, re.IGNORECASE) for name, p in CERT_PATTERNS.items()}
_REG_RE = {
    name: re.compile(p, re.IGNORECASE) for name, p in REGULATION_PATTERNS.items()
}
# One pattern for "any certification", to find hit positions in one pass
_ANY_CERT = re.compile(
    "|".join(f"(?:{p})" for p in CERT_PATTERNS.values()), re.IGNORECASE
)

CONTEXT_CHARS = 300  # either side of a hit
MAX_PASSAGE_CHARS = 1200  # merged hits stop growing past this


@dataclass(frozen=True)
class Page:
    url: str
    text: str


@dataclass(frozen=True)
class Passage:
    url: str
    text: str
    certs: frozenset[str]


# Curly quotes, dashes and non-breaking spaces, made plain
_PLAIN: dict[str, str | int | None] = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u00a0": " ",
    "\u202f": " ",
}
_PLAIN_TABLE = str.maketrans(_PLAIN)


def normalize(text: str) -> str:
    """One space between words; curly quotes and dashes made plain."""
    text = text.translate(_PLAIN_TABLE)
    return " ".join(text.split())


# "ISO 27001, 27017 and 27018": the later numbers are ISO standards too
_ISO_LIST = re.compile(
    r"\bISO(?:[\s\-:/]*IEC)?[\s\-:]*\d{4,5}(?:\s*(?:,|and|&|/)\s*\d{4,5}\b)+",
    re.IGNORECASE,
)


def _expand_iso_lists(text: str) -> str:
    return _ISO_LIST.sub(
        lambda m: re.sub(r"(?<=[,&/d])\s*(\d{4,5})\b", r" ISO \1", m.group(0)), text
    )


def certs_named(text: str) -> set[str]:
    text = _expand_iso_lists(text)
    return {name for name, pattern in _CERT_RE.items() if pattern.search(text)}


def names_cert(cert: str, text: str) -> bool:
    pattern = _CERT_RE.get(cert)
    return bool(pattern and pattern.search(_expand_iso_lists(text)))


# A type right beside "SOC 2" ("SOC 2 Type II", "SOC 2 (Type 2)",
# "soc2-type-2", "Type II SOC 2"), not merely within a few words of it
_SOC2_TYPE_BESIDE = {
    cert: re.compile(rf"{_SOC2}{_SEP}\(?{type_}|{type_}{_SEP}{_SOC2}", re.IGNORECASE)
    for cert, type_ in (("SOC2_Type1", _TYPE1), ("SOC2_Type2", _TYPE2))
}


def soc2_type(text: str) -> str | None:
    """
    The SOC 2 report type text names, when it names exactly one and names it
    right beside "SOC 2". "SOC 2 Type II" is SOC2_Type2; "SOC 2 Type I and
    Type II", or "SOC 2 Type I, working towards Type II", names both and so
    neither; "SOC 2 audit, Type II" is too far apart to be sure.
    """
    named = [cert for cert in _SOC2_TYPE_BESIDE if names_cert(cert, text)]
    if len(named) == 1 and _SOC2_TYPE_BESIDE[named[0]].search(text):
        return named[0]
    return None


# Certification names one after another, as on a trust page's badge wall
# ("Badges soc1-type-2 SOC 1 Type II soc2-type-2 SOC 2 Type II soc3 SOC 3
# iso-27001 ISO 27001"): at least LIST_MIN_CERTS of them, each within
# LIST_MAX_GAP characters of the last. Prose joins names with commas and
# "and" ("we help customers achieve SOC 1, SOC 2 and ISO 27001"); a badge
# wall does not, so those end a list, as does the end of a sentence.
LIST_MIN_CERTS = 3
LIST_MAX_GAP = 30
LIST_CONTEXT_CHARS = 120  # of the list either side of a quote, as its evidence
_LIST_BREAK = re.compile(r"[.!?;](?:\s|$)|[,&]|\b(?:and|or)\b", re.IGNORECASE)


def cert_lists(text: str) -> list[tuple[int, int]]:
    """(start, end) of each list of certification names in text."""
    runs: list[list[int]] = []
    for hit in _ANY_CERT.finditer(text):
        if runs and (
            hit.start() - runs[-1][1] <= LIST_MAX_GAP
            and not _LIST_BREAK.search(text, runs[-1][1], hit.start())
        ):
            runs[-1][1] = hit.end()
        else:
            runs.append([hit.start(), hit.end()])
    return [
        (start, end)
        for start, end in runs
        if len(certs_named(text[start:end])) >= LIST_MIN_CERTS
    ]


def in_cert_list(text: str, quote: str) -> str | None:
    """
    When quote is part of a list of certification names in text, the stretch
    of that list around it, word for word: a bare name in a list of what a
    vendor holds is the evidence there is. None when quote is not in a list.
    """
    lists = cert_lists(text)
    lowered, wanted = text.lower(), quote.lower()
    at = lowered.find(wanted)
    while wanted and at >= 0:
        end = at + len(wanted)
        for start, stop in lists:
            if at < stop and end > start:
                window = _snap(
                    text,
                    max(start, at - LIST_CONTEXT_CHARS),
                    min(stop, end + LIST_CONTEXT_CHARS),
                )
                return text[window[0] : window[1]].strip()
        at = lowered.find(wanted, at + 1)
    return None


def regulations_named(text: str) -> set[str]:
    return {name for name, pattern in _REG_RE.items() if pattern.search(text)}


def _snap(text: str, start: int, end: int) -> tuple[int, int]:
    """Widen a window to whole words."""
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    while end < len(text) and not text[end].isspace():
        end += 1
    return start, end


def find_passages(page: Page) -> list[Passage]:
    text = normalize(page.text)
    windows: list[tuple[int, int]] = []
    for hit in _ANY_CERT.finditer(text):
        start = max(0, hit.start() - CONTEXT_CHARS)
        end = min(len(text), hit.end() + CONTEXT_CHARS)
        if (
            windows
            and start <= windows[-1][1]
            and end - windows[-1][0] <= MAX_PASSAGE_CHARS
        ):
            windows[-1] = (windows[-1][0], end)
        else:
            windows.append((start, end))
    passages = []
    for start, end in windows:
        start, end = _snap(text, start, end)
        snippet = text[start:end].strip()
        passages.append(Passage(page.url, snippet, frozenset(certs_named(snippet))))
    return passages
