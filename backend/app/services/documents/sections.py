# backend/app/services/documents/sections.py
"""
A SOC 2 report split into its sections (Phase 5 item 2, ADR 0052).

SOC 2 reports follow the AICPA layout, one section after another:

    auditor_report   the independent service auditor's report (the opinion)
    assertion        management's assertion
    description      the description of the system
    testing          criteria, controls, tests of controls and results
                     (where the exceptions are)
    other            other information provided by management (often the
                     bridge letter, management's responses to exceptions)

Each section starts on a page whose first lines name it ("Section 4 -
Trust Services Criteria, Controls, Tests ...", "Independent Service
Auditor's Report", ...). sections() finds them by those headings, in code.
The map is stored with the parse, and it decides what the model reads
when a report is too long to send whole: fence_document keeps the
sections that hold the deciding facts (the opinion, the assertion, the
test results) before the long system description, instead of simply
cutting the end off, which is where the exceptions are.
"""

import re
from dataclasses import dataclass

HEADING_LINES = 4  # a heading is within the first lines of its page

# Checked in this order: "testing" before "description" because a testing
# heading often says "description of tests"
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "testing",
        re.compile(
            r"tests? of controls|controls, tests|results of tests", re.IGNORECASE
        ),
    ),
    (
        "auditor_report",
        re.compile(r"independent service auditor'?s'? report", re.IGNORECASE),
    ),
    (
        "assertion",
        re.compile(
            r"management'?s'? assertion|assertion of .{0,60}management", re.IGNORECASE
        ),
    ),
    ("other", re.compile(r"other information|bridge letter", re.IGNORECASE)),
    (
        "description",
        re.compile(r"description of (the |its )?.{0,40}system", re.IGNORECASE),
    ),
)
SECTION_HEADING = re.compile(r"^\s*section\s+(\d+|[ivx]+)\b", re.IGNORECASE)

# What the model reads first when a report must be cut (most decisive
# first). The front matter is short and names the report type and period.
PRIORITY = ("front", "auditor_report", "assertion", "testing", "other", "description")


@dataclass(frozen=True)
class Section:
    name: str
    title: str
    first_page: int  # 1-based
    last_page: int

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "title": self.title,
            "first_page": self.first_page,
            "last_page": self.last_page,
        }


def _heading(page: str) -> tuple[str, str] | None:
    """
    The section a page starts, from its first lines: "Section 4 - Tests of
    Controls ..." anywhere in the line, or a line that begins with the
    section's name ("Management's Assertion"). A cover page's title that
    only mentions one ("Report on ...'s Description of Its System") is not
    a heading.
    """
    for line in page.splitlines()[:HEADING_LINES]:
        labelled = SECTION_HEADING.search(line) is not None
        bare = line.strip().lstrip("0123456789.IVXivx -:")
        for name, pattern in PATTERNS:
            if labelled and pattern.search(line):
                return name, line.strip()[:200]
            if not labelled and len(line) <= 120 and pattern.match(bare):
                return name, line.strip()[:200]
    return None


def sections(pages: list[str]) -> list[Section]:
    """The report's sections in page order; pages before the first are "front"."""
    starts: list[tuple[int, str, str]] = []
    for number, page in enumerate(pages, start=1):
        found = _heading(page)
        if found and (not starts or starts[-1][1] != found[0]):
            starts.append((number, *found))
    if not starts or starts[0][0] != 1:
        starts.insert(0, (1, "front", "Front matter"))
    out = []
    for i, (first, name, title) in enumerate(starts):
        last = starts[i + 1][0] - 1 if i + 1 < len(starts) else len(pages)
        out.append(Section(name, title, first, last))
    return out


def reading_order(pages: list[str]) -> list[int]:
    """Page numbers, the decisive sections first (used only to cut a long report)."""
    rank = {name: i for i, name in enumerate(PRIORITY)}
    found = sections(pages)
    ordered = sorted(
        found, key=lambda s: (rank.get(s.name, len(PRIORITY)), s.first_page)
    )
    return [n for s in ordered for n in range(s.first_page, s.last_page + 1)]
