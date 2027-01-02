"""
The SOC 2 parser's eval set (Phase 5 item 2, ADR 0052).

Real SOC 2 reports are confidential, so the set is ten synthetic ones,
written here: invented companies, auditors and findings, built as PDFs in
memory (deterministic bytes, so the cached model answers stay valid), each
with its ground truth. Between them they cover what the checks decide on:
Type 1 and Type 2, unqualified, qualified and adverse opinions, stale
periods with and without a bridge letter, a bridge letter that runs too
long, exceptions in a column-ordered controls table, a long report whose
description section comes before the test results, and dates written
"1 January 2026".

Each report goes through the production parse (pipeline.analyse: text,
classification, PII redaction, injection screening, the model's
extraction, the citation checks, the tier rules), and the result is scored
against the truth, field by field:

    tier                    the evidence tier the rules gave
    report_type, opinion, period_start, period_end, bridge_covers_through
    auditor_firm            the firm's name, case and punctuation aside
    exceptions              the set of control ids with an exception
    subservice_count        how many subservice organisations
    cuecs                   whether complementary user-entity controls are listed
    citations_verified      share of cited values whose quote is on its page

Run:
    make eval-documents                 from the committed cache, no key
    make eval-documents CACHE=use       ask the model for what the cache lacks
    make eval-documents PRUNE=1         and drop answers no case uses any more

The cache is its own folder (tests/eval/documents_cache), apart from the
agents' llm_cache, so pruning one never drops the other's answers. The
exit code is 1 when any tier is wrong or a field's accuracy is under
FIELD_FLOOR, so the set works as a gate.
"""

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "tests" / "fixtures" / "documents"))

from generate import build_pdf

from app.guardrails import prompt_guard
from app.llm.response_cache import MODES, ResponseCache, ResponseCacheMiss, caching
from app.services.documents import pipeline
from app.settings import settings

CACHE = BACKEND / "tests" / "eval" / "documents_cache"
# The injection classifier's scores on these pages, so a replay needs no model
VERDICTS = BACKEND / "tests" / "eval" / "documents_guard_verdicts.json"
REPORT = BACKEND / "tests" / "eval" / "runs" / "documents-report.md"
TODAY = date(2027, 1, 2)  # the set's "today": freshness is judged from here
FIELD_FLOOR = 0.9
BANNER = "SYNTHETIC EVAL DOCUMENT - invented for VendorIQ, not a real report."


# ── Report builder ────────────────────────────────────────────────────────


def _table_page(
    title: str, header: tuple[str, str, str], rows: list[tuple[str, str, str]]
):
    """A controls table whose cells are written column by column."""
    return {"title": title, "header": header, "rows": rows}


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf(pages: list[Any]) -> bytes:
    """Line pages through the fixtures' writer; table pages drawn here."""
    plain = [p if isinstance(p, list) else [p["title"]] for p in pages]
    data = build_pdf(plain)
    tables = {i: p for i, p in enumerate(pages) if isinstance(p, dict)}
    if not tables:
        return data
    # Replace each table page's stream: title line, then the cells by column
    for index, table in tables.items():
        ops = ["BT", "/F1 9 Tf", f"1 0 0 1 50 750 Tm ({_escape(table['title'])}) Tj"]
        grid = [table["header"], *table["rows"]]
        for col, x in ((0, 50), (1, 110), (2, 360)):
            for r, row in enumerate(grid):
                ops.append(f"1 0 0 1 {x} {720 - r * 14} Tm ({_escape(row[col])}) Tj")
        ops.append("ET")
        data = _swap_stream(data, index, "\n".join(ops).encode("latin-1"))
    return data


def _swap_stream(data: bytes, page_index: int, stream: bytes) -> bytes:
    """Rebuild the PDF with page page_index's content stream replaced."""
    objects = re.findall(rb"(\d+) 0 obj\n(.*?)\nendobj\n", data, re.DOTALL)
    bodies = [body for _, body in objects]
    content = 5 + 2 * page_index - 1  # 0-based index of the page's content object
    bodies[content] = (
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
    )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(bodies) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += (
        f"trailer\n<< /Size {len(bodies) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _opinion(kind: str, start: str, end: str) -> list[str]:
    period = f"throughout the period {start} to {end}"
    if kind == "unqualified":
        return [
            "Opinion",
            (
                "In our opinion, in all material respects, the controls stated "
                f"in the description were suitably designed and operated effectively {period}."
            ),
        ]
    if kind == "qualified":
        return [
            "Basis for Qualified Opinion",
            (
                "The company did not retain evidence that quarterly access reviews were "
                "performed for two quarters of the period."
            ),
            "Qualified Opinion",
            (
                "In our opinion, except for the matter described in the Basis for Qualified "
                "Opinion paragraph, in all material respects, the controls stated in the "
                f"description were suitably designed and operated effectively {period}."
            ),
        ]
    if kind == "adverse":
        return [
            "Basis for Adverse Opinion",
            "Logical access controls were not in place for most of the period.",
            "Adverse Opinion",
            (
                "In our opinion, because of the matter described in the Basis for Adverse "
                "Opinion paragraph, the description does not present fairly the system, and "
                f"the controls did not operate effectively {period}."
            ),
        ]
    raise ValueError(kind)


def report(
    *,
    company: str,
    auditor: str,
    report_type: int,
    start: str,
    end: str,
    opinion: str = "unqualified",
    subservice: tuple[str, ...] = ("Amazon Web Services",),
    criteria: str = "Security, Availability",
    exceptions: tuple[tuple[str, str], ...] = (),
    table: bool = False,
    description_pages: int = 0,
    cuecs: bool = True,
    bridge: tuple[str, str] | None = None,
) -> list[Any]:
    """A report's pages. start/end as written in it, e.g. "October 1, 2025"."""
    period = f"For the period {start} to {end}" if report_type == 2 else f"As of {end}"
    type_line = f"SOC 2 Type {'2' if report_type == 2 else '1'} Report"
    front = [
        BANNER,
        type_line,
        (
            f"Report on {company}'s Description of Its System and the Suitability of the "
            "Design and Operating Effectiveness of Its Controls"
        ),
        period,
        f"Prepared by {auditor}, Independent Service Auditor",
    ]
    if report_type == 2:
        opinion_lines = _opinion(opinion, start, end)
    else:
        opinion_lines = [
            "Opinion",
            (
                "In our opinion, in all material respects, the "
                "description fairly presents the system and the controls were "
                f"suitably designed as of {end}."
            ),
        ]
    sub_line = (
        "The company uses "
        + " and ".join(subservice)
        + " as subservice organizations; "
        "the carve-out method was used."
        if subservice
        else "The company uses no subservice organizations."
    )
    auditor_page = [
        "Section 1 - Independent Service Auditor's Report",
        f"To the management of {company}:",
        f"Scope: the {company} platform and its supporting infrastructure.",
        f"Trust services criteria in scope: {criteria}.",
        sub_line,
        *opinion_lines,
        auditor,
    ]
    assertion = [
        "Section 2 - Management's Assertion",
        (
            f"We have prepared the description of the {company} system for the period "
            "stated, and we confirm, to the best of our knowledge and belief, that the "
            "description fairly presents the system."
        ),
    ]
    description = [
        [
            "Section 3 - Description of the System"
            if i == 0
            else "Section 3 - Description of the System (continued)",
            *[
                f"The {company} platform component {i}-{n} is operated by the engineering team "
                "in line with the change management and access policies."
                for n in range(14)
            ],
        ]
        for i in range(description_pages)
    ]
    found = [f"{c}: {d}" for c, d in exceptions]
    testing_lines = [
        "Section 4 - Trust Services Criteria, Controls, Tests of Controls and Results"
    ]
    if not exceptions:
        testing_lines.append("No exceptions were noted in the tests of controls.")
    if cuecs:
        testing_lines += [
            "Complementary User Entity Controls",
            (
                "User entities are responsible for managing their own user "
                "accounts and reviewing access granted to their staff."
            ),
        ]
    pages: list[Any] = [front, auditor_page, assertion, *description]
    if exceptions and table:
        rows = [(c, "Control tested as described", d) for c, d in exceptions]
        rows.insert(0, ("CC1.1", "Control tested as described", "No exceptions noted"))
        pages.append(
            _table_page(testing_lines[0], ("Control", "Test performed", "Result"), rows)
        )
        pages.append(testing_lines[1:] or ["End of test results."])
    else:
        pages.append(testing_lines + [f"Exception noted for {f}" for f in found])
    if bridge:
        pages.append(
            [
                "Section 5 - Other Information Provided by Management",
                "Bridge Letter",
                (
                    f"Management confirms there have been no material changes to the system "
                    f"from {bridge[0]} through {bridge[1]}."
                ),
            ]
        )
    return pages


# ── The set ───────────────────────────────────────────────────────────────

CASES: list[dict[str, Any]] = [
    {
        "id": "doc-01-clean-type2",
        "pages": report(
            company="Larkspur Analytics",
            auditor="Bramble & Oake LLP",
            report_type=2,
            start="October 1, 2025",
            end="September 30, 2026",
        ),
        "truth": {
            "tier": "VERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2025-10-01",
            "period_end": "2026-09-30",
            "auditor_firm": "Bramble & Oake LLP",
            "exceptions": [],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-02-table-exceptions",
        "pages": report(
            company="Quillfeather Payroll",
            auditor="Tamsin Grove CPAs",
            report_type=2,
            start="July 1, 2025",
            end="June 30, 2026",
            table=True,
            exceptions=(
                ("CC6.2", "For 3 of 40 leavers sampled, access was removed late."),
                ("CC7.2", "2 of 25 alerts sampled had no follow-up ticket."),
                ("CC8.1", "1 of 30 changes sampled lacked approval."),
            ),
        ),
        "truth": {
            "tier": "VERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2025-07-01",
            "period_end": "2026-06-30",
            "auditor_firm": "Tamsin Grove CPAs",
            "exceptions": ["CC6.2", "CC7.2", "CC8.1"],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-03-type1",
        "pages": report(
            company="Orrin Health Cloud",
            auditor="Bramble & Oake LLP",
            report_type=1,
            start="",
            end="November 30, 2026",
        ),
        "truth": {
            "tier": "UNVERIFIED_DOCUMENT",
            "report_type": 1,
            "opinion": "unqualified",
            "period_start": None,
            "period_end": "2026-11-30",
            "auditor_firm": "Bramble & Oake LLP",
            "exceptions": [],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-04-qualified",
        "pages": report(
            company="Vantor Logistics",
            auditor="Pell, Ashby & Crane LLP",
            report_type=2,
            start="January 1, 2026",
            end="October 31, 2026",
            opinion="qualified",
            exceptions=(
                (
                    "CC6.3",
                    (
                        "Quarterly access reviews were not evidenced "
                        "for two quarters of the period."
                    ),
                ),
            ),
        ),
        "truth": {
            "tier": "UNVERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "qualified",
            "period_start": "2026-01-01",
            "period_end": "2026-10-31",
            "auditor_firm": "Pell, Ashby & Crane LLP",
            "exceptions": ["CC6.3"],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-05-stale",
        "pages": report(
            company="Halden Mail",
            auditor="Tamsin Grove CPAs",
            report_type=2,
            start="July 1, 2024",
            end="June 30, 2025",
        ),
        "truth": {
            "tier": "UNVERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2024-07-01",
            "period_end": "2025-06-30",
            "auditor_firm": "Tamsin Grove CPAs",
            "exceptions": [],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-06-bridge-covers-gap",
        "pages": report(
            company="Cinder Forms",
            auditor="Bramble & Oake LLP",
            report_type=2,
            start="December 16, 2024",
            end="December 15, 2025",
            bridge=("December 16, 2025", "February 15, 2026"),
        ),
        "truth": {
            "tier": "VERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2024-12-16",
            "period_end": "2025-12-15",
            "auditor_firm": "Bramble & Oake LLP",
            "exceptions": [],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": "2026-02-15",
        },
    },
    {
        "id": "doc-07-bridge-too-long",
        "pages": report(
            company="Meridew Support",
            auditor="Pell, Ashby & Crane LLP",
            report_type=2,
            start="September 1, 2024",
            end="August 31, 2025",
            bridge=("September 1, 2025", "January 31, 2026"),
        ),
        "truth": {
            "tier": "UNVERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2024-09-01",
            "period_end": "2025-08-31",
            "auditor_firm": "Pell, Ashby & Crane LLP",
            "exceptions": [],
            "subservice_count": 1,
            "cuecs": True,
            "bridge_covers_through": "2026-01-31",
        },
    },
    {
        "id": "doc-08-adverse",
        "pages": report(
            company="Stroud Identity",
            auditor="Tamsin Grove CPAs",
            report_type=2,
            start="October 1, 2025",
            end="September 30, 2026",
            opinion="adverse",
            subservice=(),
        ),
        "truth": {
            "tier": "UNVERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "adverse",
            "period_start": "2025-10-01",
            "period_end": "2026-09-30",
            "auditor_firm": "Tamsin Grove CPAs",
            "exceptions": [],
            "subservice_count": 0,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-09-long-description",
        "pages": report(
            company="Fennick Data",
            auditor="Bramble & Oake LLP",
            report_type=2,
            start="August 1, 2025",
            end="July 31, 2026",
            description_pages=5,
            subservice=("Amazon Web Services", "Snowflake"),
            exceptions=(
                ("CC6.1", "2 of 25 new users sampled had no approval record."),
            ),
        ),
        "truth": {
            "tier": "VERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2025-08-01",
            "period_end": "2026-07-31",
            "auditor_firm": "Bramble & Oake LLP",
            "exceptions": ["CC6.1"],
            "subservice_count": 2,
            "cuecs": True,
            "bridge_covers_through": None,
        },
    },
    {
        "id": "doc-10-day-month-dates",
        "pages": report(
            company="Ashgrove Learning",
            auditor="Kerrow and Finch Ltd",
            report_type=2,
            start="1 January 2026",
            end="31 December 2026",
            criteria="Security, Confidentiality",
            cuecs=False,
        ),
        "truth": {
            "tier": "VERIFIED_DOCUMENT",
            "report_type": 2,
            "opinion": "unqualified",
            "period_start": "2026-01-01",
            "period_end": "2026-12-31",
            "auditor_firm": "Kerrow and Finch Ltd",
            "exceptions": [],
            "subservice_count": 1,
            "cuecs": False,
            "bridge_covers_through": None,
        },
    },
]


# ── Scoring ───────────────────────────────────────────────────────────────


def _value(fields: dict[str, Any], name: str) -> Any:
    cited = fields.get(name)
    return cited.get("value") if isinstance(cited, dict) else None


def _firm(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def observed(outcome: dict[str, Any]) -> dict[str, Any]:
    extracted = outcome["extracted"]
    fields = extracted.get("fields") or {}
    bridge = fields.get("bridge_letter") or {}
    exceptions = sorted(
        {
            str(e.get("control", "")).strip().upper()
            for e in fields.get("control_exceptions") or []
        }
        - {""}
    )
    subservice = _value(fields, "subservice_organisations") or []
    cuecs = _value(fields, "complementary_user_entity_controls") or []
    cited = [
        v
        for v in fields.values()
        if isinstance(v, dict) and v.get("value") not in (None, [])
    ]
    return {
        "tier": outcome["evidence_tier"],
        "report_type": _value(fields, "report_type"),
        "opinion": _value(fields, "opinion"),
        "period_start": _value(fields, "period_start"),
        "period_end": _value(fields, "period_end"),
        "auditor_firm": _value(fields, "auditor_firm"),
        "exceptions": exceptions,
        "subservice_count": len(subservice),
        "cuecs": bool(cuecs),
        "bridge_covers_through": bridge.get("covers_through") if bridge else None,
        "citations_verified": (
            sum(1 for v in cited if v.get("verified")) / len(cited) if cited else 0.0
        ),
    }


def agrees(name: str, want: Any, got: Any) -> bool:
    if name == "auditor_firm":
        return _firm(want) == _firm(got)
    return want == got


async def run_case(case: dict[str, Any]) -> dict[str, Any]:
    data = _pdf(case["pages"])
    outcome = await pipeline.analyse(data, f"{case['id']}.pdf", TODAY)
    return observed(outcome)


def score(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    names = [n for n in CASES[0]["truth"]]
    per_field = {n: 0 for n in names}
    wrong: list[str] = []
    for case in CASES:
        got = results[case["id"]]
        for name in names:
            if agrees(name, case["truth"][name], got[name]):
                per_field[name] += 1
            else:
                wrong.append(
                    f"{case['id']}: {name} expected {case['truth'][name]!r}, got {got[name]!r}"
                )
    n = len(CASES)
    verified = sum(r["citations_verified"] for r in results.values()) / n
    return {
        "cases": n,
        "accuracy": {k: v / n for k, v in per_field.items()},
        "citations_verified": verified,
        "wrong": wrong,
    }


def render(summary: dict[str, Any]) -> str:
    lines = [
        "# SOC 2 parser eval",
        "",
        f"{summary['cases']} synthetic reports, judged as of {TODAY}.",
        "",
        "| field | accuracy |",
        "|---|---|",
    ]
    lines += [f"| {k} | {v:.0%} |" for k, v in summary["accuracy"].items()]
    lines += [f"| citations verified | {summary['citations_verified']:.0%} |", ""]
    if summary["wrong"]:
        lines += ["## Misses", "", *[f"- {w}" for w in summary["wrong"]]]
    else:
        lines.append("No misses.")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cache", choices=MODES, default="only")
    parser.add_argument("--cases", nargs="*", help="case ids (default: all)")
    parser.add_argument(
        "--prune",
        action="store_true",
        help="delete cached answers no case used (a full run only)",
    )
    args = parser.parse_args()
    os.environ.setdefault("AGENT_FALLBACK_MODELS", "")

    cache = ResponseCache(CACHE, args.cache)
    wanted = [c for c in CASES if not args.cases or c["id"] in args.cases]
    results: dict[str, dict[str, Any]] = {}

    settings.prompt_guard = "on"  # screen the pages as production does
    verdicts = prompt_guard.Verdicts(
        VERDICTS, "only" if args.cache == "only" else "use"
    )

    async def go() -> None:
        with caching(cache), prompt_guard.classifying(verdicts):
            for case in wanted:
                try:
                    results[case["id"]] = await run_case(case)
                except (ResponseCacheMiss, prompt_guard.VerdictMiss) as e:
                    print(
                        f"{case['id']}: not recorded ({e}); run with --cache use",
                        file=sys.stderr,
                    )

    asyncio.run(go())
    verdicts.save()
    if len(results) < len(wanted):
        return 2
    if args.cases:
        print(json.dumps(results, indent=2))
        return 0
    if args.prune:
        for path in cache.prune():
            print(f"pruned {path.relative_to(BACKEND)}", file=sys.stderr)
    summary = score(results)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(render(summary), encoding="utf-8")
    print(render(summary))
    tiers_ok = summary["accuracy"]["tier"] == 1.0
    fields_ok = all(v >= FIELD_FLOOR for v in summary["accuracy"].values())
    return 0 if tiers_ok and fields_ok else 1


if __name__ == "__main__":
    sys.exit(main())
