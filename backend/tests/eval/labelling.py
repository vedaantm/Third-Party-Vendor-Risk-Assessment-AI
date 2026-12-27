"""
Labelling discipline (Phase 2, item 4; ADR 0032): a second labeller, blind,
and how far two labellers agree.

    python tests/eval/labelling.py packet [--size 20] [--seed 2026] [--out DIR]
    python tests/eval/labelling.py agreement SHEET [--against SHEET]
    python tests/eval/labelling.py review [--out FILE]
    python tests/eval/labelling.py apply SHEET

packet      writes a blind packet (packet.md: the rubric and each case's
            evidence, no label) and an answer sheet (answers.csv) for a
            second person. The cases are a fixed, stratified sample.
agreement   compares a filled answer sheet with the dataset's labels (or
            with another sheet): Cohen's kappa with a 95% interval, the
            confusion matrix, and every disagreement with its notes. The
            disagreements are where the rubric needs rewriting.
review      writes the owner's review sheet: every draft label with its
            evidence, to mark agree or disagree.
apply       marks the labels a filled review sheet agrees with as
            "reviewed" in the dataset. A disagreement changes nothing: a
            label is corrected by hand, with its basis, in a PR.
"""

import argparse
import csv
import json
import math
import random
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).parent
GOLDEN = HERE / "golden_dataset.json"
OUT = HERE / "labelling"
DECISIONS = ("APPROVE", "REVIEW", "REJECT")
# Words that would tell a blind labeller the answer
LEAK = re.compile(r"\b(APPROVE|REVIEW|REJECT|[Rr]ecommend\w*)\b")
ANSWER_COLUMNS = ["case_id", "vendor", "buyer", "label", "note"]
REVIEW_COLUMNS = [
    "case_id",
    "vendor",
    "buyer",
    "draft_label",
    "evidence",
    "verdict",
    "note",
]
VERDICTS = ("agree", "disagree")
# Tags that describe how a case was built, not what it tests
DESCRIPTIVE = {
    "approve",
    "review",
    "reject",
    "domain-added",
    "domain-quirk",
    "no-market-data",
}


class LabellingError(Exception):
    pass


# ── the dataset ──────────────────────────────────────────────────────────


def load(path: Path = GOLDEN) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def buyer(case: dict, data: dict) -> str:
    p = case.get("client_profile") or data["_metadata"]["default_client_profile"]
    return (
        f"{p['industry']} buyer, {p['risk_appetite']} risk appetite, "
        f"dealbreakers: {', '.join(p['dealbreakers']) or 'none'}"
    )


def evidence(case: dict) -> list[str]:
    """The label's basis without its first line, which states the decision."""
    return list(case.get("label_basis") or [])[1:]


def kind(case: dict) -> str:
    """What a case tests: its first tag that is not descriptive."""
    return next((t for t in case.get("tags", []) if t not in DESCRIPTIVE), "other")


# ── packet ───────────────────────────────────────────────────────────────


def sample(cases: list[dict], size: int, seed: int) -> list[dict]:
    """
    A blind-labelling sample: only cases with written evidence, about a
    third of each decision (kappa is unstable when one class dominates),
    spread over what the cases test, in a shuffled order. The same
    dataset, size and seed give the same sample.
    """
    pool = [c for c in cases if evidence(c)]
    by_decision = defaultdict(list)
    for c in pool:
        by_decision[c["expected_recommendation"]].append(c)
    if size > len(pool):
        raise LabellingError(f"only {len(pool)} cases have evidence; asked for {size}")
    quota = {d: min(len(by_decision[d]), size // 3) for d in DECISIONS}
    for d in ("REVIEW", "REJECT", "APPROVE"):  # the remainder, largest class first
        while sum(quota.values()) < size and quota[d] < len(by_decision[d]):
            quota[d] += 1
    rng = random.Random(seed)
    chosen: list[dict] = []
    for d in DECISIONS:
        groups = defaultdict(list)
        for c in sorted(by_decision[d], key=lambda c: c["id"]):
            groups[kind(c)].append(c)
        for g in groups.values():
            rng.shuffle(g)
        order = sorted(groups)
        rng.shuffle(order)
        picked: list[dict] = []
        while len(picked) < quota[d]:  # round-robin over what the cases test
            for k in order:
                if groups[k] and len(picked) < quota[d]:
                    picked.append(groups[k].pop())
        chosen += picked
    rng.shuffle(chosen)
    return chosen


def packet_text(chosen: list[dict], data: dict, seed: int) -> str:
    crit = data["_metadata"]["label_criteria"]
    lines = [
        "# VendorIQ labelling packet",
        "",
        (
            f"{len(chosen)} vendors, chosen with seed {seed} from golden dataset "
            f"version {data['_metadata']['version']}. Label each one **APPROVE**, "
            "**REVIEW** or **REJECT** in `answers.csv`, using only the rubric and "
            "the evidence below. Work alone, and do not look at the dataset or "
            "at anyone else's labels. If a case is unclear, choose the label you "
            "think is right and say why in the note: those notes are how the "
            "rubric gets fixed."
        ),
        "",
        f"## Rubric (version {crit['version']})",
        "",
        f"Order: {crit['order']}",
        "",
    ]
    for d in ("REJECT", "APPROVE", "REVIEW"):
        lines += [f"- **{d}**: {crit[d]}", ""]
    for c in chosen:
        lines += [f"## {c['id']}: {c['vendor_name']}", "", f"- Buyer: {buyer(c, data)}"]
        lines += [f"- Vendor industry: {c['industry']}", "", "Evidence:", ""]
        lines += [f"1. {e}" for e in evidence(c)]
        lines.append("")
    return "\n".join(lines)


def write_packet(
    out: Path, size: int, seed: int, data: dict | None = None
) -> list[dict]:
    data = data or load()
    chosen = sample(data["cases"], size, seed)
    text = packet_text(chosen, data, seed)
    shown = [
        line
        for c in chosen
        for line in (c["vendor_name"], buyer(c, data), *evidence(c))
    ]
    leaks = sorted({m.group(1) for line in shown for m in LEAK.finditer(line)})
    if leaks:
        raise LabellingError(
            f"the evidence names a decision ({', '.join(leaks)}): not blind"
        )
    out.mkdir(parents=True, exist_ok=True)
    (out / "packet.md").write_text(text, encoding="utf-8")
    with (out / "answers.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(ANSWER_COLUMNS)
        for c in chosen:  # the packet's shuffled order: sorted ids group the decisions
            w.writerow([c["id"], c["vendor_name"], buyer(c, data), "", ""])
    return chosen


# ── sheets ───────────────────────────────────────────────────────────────


def read_sheet(path: Path, column: str, allowed: tuple[str, ...]) -> dict[str, dict]:
    """case_id -> row, refused when a value is missing or not allowed."""
    try:
        with path.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    except OSError as e:
        raise LabellingError(f"{path}: not readable ({e})") from e
    if not rows or column not in rows[0] or "case_id" not in rows[0]:
        raise LabellingError(f"{path}: needs the columns case_id and {column}")
    sheet: dict[str, dict] = {}
    blank, bad, twice = [], [], []
    for row in rows:
        cid = (row.get("case_id") or "").strip()
        value = (row.get(column) or "").strip()
        if not cid:
            continue
        if cid in sheet:
            twice.append(cid)
        if not value:
            blank.append(cid)
        elif value.upper() not in {a.upper() for a in allowed}:
            bad.append(f"{cid} ({value!r})")
        sheet[cid] = {
            **row,
            column: value.upper() if allowed == DECISIONS else value.lower(),
        }
    for what, ids in (("appear twice", twice), ("have no " + column, blank)):
        if ids:
            raise LabellingError(f"{path}: {', '.join(ids)} {what}")
    if bad:
        raise LabellingError(
            f"{path}: {column} must be one of {', '.join(allowed)}: {', '.join(bad)}"
        )
    return sheet


# ── agreement ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Agreement:
    n: int
    observed: float
    expected: float
    kappa: float | None  # None when chance agreement is 1: kappa is undefined
    low: float | None
    high: float | None
    matrix: dict[tuple[str, str], int]


def cohen_kappa(pairs: list[tuple[str, str]], categories=DECISIONS) -> Agreement:
    """
    Cohen's kappa for two labellers, with Cohen's (1960) large-sample
    standard error for the 95% interval. With 20 cases the interval is
    wide: report it, not the point alone.
    """
    n = len(pairs)
    if n == 0:
        raise LabellingError("no case was labelled by both")
    matrix = Counter(pairs)
    po = sum(matrix[(k, k)] for k in categories) / n
    a, b = Counter(x for x, _ in pairs), Counter(y for _, y in pairs)
    pe = sum(a[k] * b[k] for k in categories) / n**2
    if math.isclose(pe, 1.0):
        return Agreement(n, po, pe, None, None, None, dict(matrix))
    kappa = (po - pe) / (1 - pe)
    se = math.sqrt(po * (1 - po) / (n * (1 - pe) ** 2))
    return Agreement(
        n,
        po,
        pe,
        kappa,
        max(-1.0, kappa - 1.96 * se),
        min(1.0, kappa + 1.96 * se),
        dict(matrix),
    )


def strength(kappa: float) -> str:
    """Landis and Koch (1977)."""
    for top, word in (
        (0.0, "poor"),
        (0.2, "slight"),
        (0.4, "fair"),
        (0.6, "moderate"),
        (0.8, "substantial"),
    ):
        if kappa <= top:
            return word
    return "almost perfect"


def agreement_report(
    first: dict[str, dict],
    second: dict[str, dict],
    names: tuple[str, str],
    cases: dict[str, dict],
) -> str:
    unknown = sorted(set(first) - set(cases)) + sorted(set(second) - set(cases))
    if unknown:
        raise LabellingError(f"not in the golden dataset: {', '.join(unknown)}")
    both = sorted(set(first) & set(second))
    pairs = [(first[c]["label"], second[c]["label"]) for c in both]
    ag = cohen_kappa(pairs)
    a, b = names
    lines = [f"# Labelling agreement: {a} and {b}", ""]
    if ag.kappa is None:
        lines.append(
            f"**{ag.n} cases.** Kappa is undefined: both labellers gave every case the same label."
        )
    else:
        lines.append(
            f"**{ag.n} cases. Cohen's kappa {ag.kappa:.2f}** (95% interval {ag.low:.2f} to "
            f"{ag.high:.2f}): {strength(ag.kappa)} agreement. Observed agreement "
            f"{ag.observed:.0%}; chance alone would give {ag.expected:.0%}."
        )
    only = sorted(set(first) ^ set(second))
    if only:
        lines.append(f"\nLeft out, labelled by one only: {', '.join(only)}.")
    lines += [
        "",
        f"| {a} \\ {b} | " + " | ".join(DECISIONS) + " |",
        "|---|" + "---|" * len(DECISIONS),
    ]
    for x in DECISIONS:
        lines.append(
            f"| {x} | "
            + " | ".join(str(ag.matrix.get((x, y), 0)) for y in DECISIONS)
            + " |"
        )
    differ = [c for c in both if first[c]["label"] != second[c]["label"]]
    lines += ["", f"## Disagreements ({len(differ)})", ""]
    if not differ:
        lines.append("None.")
    for c in differ:
        lines.append(
            f"- **{c}** ({cases[c]['vendor_name']}): {a} {first[c]['label']}, {b} {second[c]['label']}"
        )
        for who, row in ((a, first[c]), (b, second[c])):
            if (row.get("note") or "").strip():
                lines.append(f"  - {who}'s note: {row['note'].strip()}")
    lines += [
        "",
        (
            "Each disagreement is a place the rubric can be read two ways: settle the "
            "case, then rewrite the rule so the next labeller cannot misread it."
        ),
    ]
    return "\n".join(lines)


def dataset_sheet(cases: dict[str, dict], ids) -> dict[str, dict]:
    return {
        c: {"case_id": c, "label": cases[c]["expected_recommendation"], "note": ""}
        for c in ids
    }


# ── review and apply ─────────────────────────────────────────────────────


def write_review(path: Path, data: dict | None = None) -> int:
    data = data or load()
    drafts = [c for c in data["cases"] if c.get("label_status") != "reviewed"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(REVIEW_COLUMNS)
        for c in drafts:
            basis = c.get("label_basis") or [
                c.get("ground_truth_compliance", ""),
                c.get("ground_truth_financial", ""),
                c.get("manual_notes", ""),
            ]
            w.writerow(
                [
                    c["id"],
                    c["vendor_name"],
                    buyer(c, data),
                    c["expected_recommendation"],
                    "\n".join(b for b in basis if b),
                    "",
                    "",
                ]
            )
    return len(drafts)


STATUS = re.compile(r'"label_status": "(draft|reviewed)"')


def apply_review(
    sheet_path: Path, golden: Path = GOLDEN
) -> tuple[list[str], list[str]]:
    """Marks agreed labels reviewed, editing only their label_status line."""
    sheet = read_sheet(sheet_path, "verdict", VERDICTS)
    text = golden.read_text(encoding="utf-8")
    cases = {c["id"]: c for c in json.loads(text)["cases"]}
    unknown = sorted(set(sheet) - set(cases))
    if unknown:
        raise LabellingError(f"not in the golden dataset: {', '.join(unknown)}")
    changed_label = [
        c
        for c, row in sheet.items()
        if (row.get("draft_label") or "").strip().upper()
        not in ("", cases[c]["expected_recommendation"])
    ]
    if changed_label:
        raise LabellingError(
            f"the label changed since the sheet was written: {', '.join(changed_label)}; write a new sheet"
        )
    agreed = sorted(c for c, row in sheet.items() if row["verdict"] == "agree")
    for cid in agreed:
        start = text.index(f'"id": "{cid}"')
        end = text.find('"id": "case-', start + 1)
        end = len(text) if end == -1 else end
        block, hits = STATUS.subn(
            '"label_status": "reviewed"', text[start:end], count=1
        )
        if not hits:
            raise LabellingError(f"{cid}: no label_status in the dataset")
        text = text[:start] + block + text[end:]
    after = {c["id"]: c for c in json.loads(text)["cases"]}  # still valid JSON
    for cid, case in cases.items():  # and nothing else changed
        expect = {**case, "label_status": "reviewed"} if cid in agreed else case
        if after[cid] != expect:
            raise LabellingError(f"{cid}: editing label_status changed more than that")
    golden.write_text(text, encoding="utf-8")
    disagreed = sorted(c for c, row in sheet.items() if row["verdict"] == "disagree")
    return agreed, disagreed


# ── command line ─────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser(
        "packet", help="blind packet and answer sheet for a second labeller"
    )
    p.add_argument("--size", type=int, default=20)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--out", type=Path, default=OUT)
    a = sub.add_parser(
        "agreement", help="Cohen's kappa between a sheet and the dataset, or two sheets"
    )
    a.add_argument("sheet", type=Path)
    a.add_argument(
        "--against",
        type=Path,
        help="a second filled sheet (default: the dataset's labels)",
    )
    r = sub.add_parser("review", help="the owner's review sheet for every draft label")
    r.add_argument("--out", type=Path, default=OUT / "review.csv")
    y = sub.add_parser(
        "apply", help="mark the labels a review sheet agrees with as reviewed"
    )
    y.add_argument("sheet", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "packet":
            chosen = write_packet(args.out, args.size, args.seed)
            count = Counter(c["expected_recommendation"] for c in chosen)
            print(
                f"wrote {args.out / 'packet.md'} and {args.out / 'answers.csv'}: {len(chosen)} cases "
                f"({', '.join(f'{count[d]} {d}' for d in DECISIONS)}; the labeller is not told)"
            )
        elif args.command == "agreement":
            cases = {c["id"]: c for c in load()["cases"]}
            first = read_sheet(args.sheet, "label", DECISIONS)
            if args.against:
                second, names = (
                    read_sheet(args.against, "label", DECISIONS),
                    (args.sheet.stem, args.against.stem),
                )
            else:
                second, names = (
                    dataset_sheet(cases, first),
                    (args.sheet.stem, "dataset"),
                )
            print(agreement_report(first, second, names, cases))
        elif args.command == "review":
            n = write_review(args.out)
            print(
                f"wrote {args.out}: {n} draft labels. Fill verdict (agree or disagree), then: make label-apply SHEET={args.out}"
            )
        else:
            agreed, disagreed = apply_review(args.sheet)
            print(f"marked {len(agreed)} labels reviewed")
            if disagreed:
                print(
                    f"{len(disagreed)} disagreed, left as drafts: {', '.join(disagreed)}. "
                    "Correct each label and its label_basis by hand, in a PR."
                )
    except LabellingError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
