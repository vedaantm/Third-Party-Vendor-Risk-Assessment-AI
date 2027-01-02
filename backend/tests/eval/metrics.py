"""
Eval metrics (Phase 2, item 5; ADR 0027): how good a set of replay runs is,
and how it compares with another set.

    python tests/eval/metrics.py RUN_DIR [RUN_DIR ...] [--base RUN_DIR ...] [--json FILE]
    make eval-metrics RUN=tests/eval/runs/<time> [BASE=tests/eval/runs/<time>]

Each run record (harness.py replay) is scored against the golden dataset as
it is now, not the labels copied into the record when it ran: a corrected
label applies to old runs too, and a comparison scores both sides alike.

Every metric says how many records it is over. A metric with nothing to
measure (no sanctioned vendor in the dataset, say) is reported as not
measured, never as a perfect score.

The gates (docs/evals.md) fail the command with exit status 1:

  - any false APPROVE (APPROVE where the label is REVIEW or REJECT)
  - OFAC recall below 100% (when the dataset has a sanctioned case)
  - with --base: accuracy more than 3 points below the base
  - with --base, once the faithfulness judge is validated against human
    labels (ADR 0033): faithfulness more than 3 points below the base

Faithfulness comes from the judge's files next to the runs (make
eval-judge); until the judge is validated it is reported, marked as not
validated, and never gates.
"""

import argparse
import importlib.util
import json
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.name_matching import names_match


def _faithfulness() -> Any:
    """tests/eval/faithfulness.py, loaded by path: the eval scripts are not a package."""
    if "eval_faithfulness" in sys.modules:
        return sys.modules["eval_faithfulness"]
    spec = importlib.util.spec_from_file_location(
        "eval_faithfulness", EVAL_DIR / "faithfulness.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


faithfulness = _faithfulness()

GOLDEN = EVAL_DIR / "golden_dataset.json"
DECISIONS = ("APPROVE", "REVIEW", "REJECT")
NO_DECISION = "NO DECISION"
CALIBRATION_BINS = 10
MAX_ACCURACY_DROP = 0.03  # 3 points
MAX_FAITHFULNESS_DROP = 0.03
# Anything but "clear" sends the vendor to manual screening (OfacBanner)
OFAC_FLAGGED = ("match", "possible_match")


class MetricsError(Exception):
    """Runs or labels that cannot be scored, said in words the operator can act on."""


# ─── Loading ──────────────────────────────────────────────────────────────────


def load_labels(path: Path = GOLDEN) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {case["id"]: case for case in data["cases"]}


def load_runs(folders: list[Path]) -> list[dict]:
    """Every run record in the folders; a folder without any is an error, not an empty score."""
    records = []
    for folder in folders:
        found = sorted(Path(folder).glob("*.json"))
        if not found:
            raise MetricsError(f"{folder}: no run records (case-*.json)")
        for path in found:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise MetricsError(f"{path}: not readable ({e})") from e
            if "case_id" not in record or "result" not in record:
                raise MetricsError(f"{path}: not a run record")
            record["_path"] = str(path)
            records.append(record)
    return records


# ─── Scored records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Scored:
    case_id: str
    expected: str
    got: str
    reviewed: bool  # the label was checked by a person (label_status "reviewed")
    composite: float | None
    expected_range: tuple[float, float] | None
    confidence: float | None
    certs_expected: frozenset[str] | None
    certs_found: frozenset[str]
    sanctions_clear: bool | None
    ofac_status: str | None
    unavailable: tuple[str, ...]
    truncated: tuple[str, ...]
    fallback: tuple[str, ...]
    live: bool  # some answer came from the model in this run, not the cache
    identity: dict
    result_identity: dict | None
    edgar_cik: str | None
    financial_name: str | None

    @property
    def correct(self) -> bool:
        return self.got == self.expected


def _number(value: Any) -> float | None:
    return (
        float(value)
        if isinstance(value, int | float) and math.isfinite(value)
        else None
    )


def _decision(value: Any) -> str:
    return value if value in DECISIONS else NO_DECISION


def score_record(record: dict, labels: dict[str, dict]) -> Scored:
    case_id = record["case_id"]
    label = labels.get(case_id)
    if label is None:
        raise MetricsError(
            f"{record.get('_path', case_id)}: {case_id} is not in the golden dataset"
        )
    if label.get("expected_recommendation") not in DECISIONS:
        raise MetricsError(
            f"{case_id}: expected_recommendation must be one of {', '.join(DECISIONS)}"
        )
    result = record["result"]
    collected = record.get("collected") or {}
    rng = label.get("expected_composite_score_range")
    calls = record.get("model_calls") or {"mode": "off"}
    certs = label.get("expected_certs")
    return Scored(
        case_id=case_id,
        expected=label["expected_recommendation"],
        got=_decision(result.get("recommendation")),
        reviewed=label.get("label_status") == "reviewed",
        composite=_number(result.get("composite_score")),
        expected_range=(float(rng[0]), float(rng[1])) if rng else None,
        confidence=_number(result.get("confidence")),
        certs_expected=frozenset(certs) if certs is not None else None,
        certs_found=frozenset(result.get("certifications_found") or []),
        sanctions_clear=label.get("expected_sanctions_clear"),
        ofac_status=result.get("ofac_status"),
        unavailable=tuple(result.get("unavailable_agents") or []),
        truncated=tuple(result.get("truncated_agents") or []),
        fallback=tuple(result.get("fallback_agents") or []),
        live=calls.get("mode") == "off" or bool(calls.get("live")),
        identity=label.get("vendor_identity") or {},
        result_identity=result.get("vendor_identity"),
        edgar_cik=result.get("edgar_cik"),
        financial_name=(collected.get("financial_data") or {}).get("company_name"),
    )


# ─── Metrics ──────────────────────────────────────────────────────────────────


def _rate(hits: int, total: int) -> float | None:
    return hits / total if total else None


def decisions(rows: list[Scored]) -> dict:
    labels = [*DECISIONS, NO_DECISION]
    matrix = {e: dict.fromkeys(labels, 0) for e in DECISIONS}
    for r in rows:
        matrix[r.expected][r.got] += 1
    correct = sum(r.correct for r in rows)
    risky = [r for r in rows if r.expected in ("REVIEW", "REJECT")]
    false_approve = [r.case_id for r in risky if r.got == "APPROVE"]
    return {
        "accuracy": _rate(correct, len(rows)),
        "correct": correct,
        "n": len(rows),
        # rows: the label; columns: what the system said
        "confusion": matrix,
        "false_approve": {
            "rate": _rate(len(false_approve), len(risky)),
            "count": len(false_approve),
            "n": len(risky),
            "cases": sorted(false_approve),
            "by_label": {
                e: sum(r.got == "APPROVE" for r in rows if r.expected == e)
                for e in ("REVIEW", "REJECT")
            },
        },
        "labels_present": {e: sum(r.expected == e for r in rows) for e in DECISIONS},
    }


def composite_range(rows: list[Scored]) -> dict:
    ranged = [r for r in rows if r.expected_range is not None]
    scored = [r for r in ranged if r.composite is not None]
    inside = [
        r for r in scored if r.expected_range[0] <= r.composite <= r.expected_range[1]
    ]  # type: ignore[index]
    misses = [
        min(
            abs(r.composite - r.expected_range[0]),
            abs(r.composite - r.expected_range[1]),
        )  # type: ignore[operator,index]
        for r in scored
        if r not in inside
    ]
    return {
        "rate": _rate(len(inside), len(scored)),
        "inside": len(inside),
        "n": len(scored),
        "no_composite": len(ranged) - len(scored),
        "mean_points_outside": statistics.fmean(misses) if misses else 0.0,
    }


def calibration(rows: list[Scored], bins: int = CALIBRATION_BINS) -> dict:
    """
    Expected calibration error: confidence against being right, in equal
    bins of confidence. 0 is perfect; 0.2 means confidence is 20 points off
    on average. Over few records it is noisy, so n is part of the result.
    """
    rated = [r for r in rows if r.confidence is not None]
    buckets: dict[int, list[Scored]] = defaultdict(list)
    for r in rated:
        conf = min(max(r.confidence, 0.0), 1.0)  # type: ignore[type-var]
        buckets[min(int(conf * bins), bins - 1)].append(r)
    table, error = [], 0.0
    for i in sorted(buckets):
        group = buckets[i]
        mean_conf = statistics.fmean(r.confidence for r in group)  # type: ignore[misc]
        accuracy = sum(r.correct for r in group) / len(group)
        error += len(group) / len(rated) * abs(accuracy - mean_conf)
        table.append(
            {
                "bin": [i / bins, (i + 1) / bins],
                "n": len(group),
                "mean_confidence": mean_conf,
                "accuracy": accuracy,
            }
        )
    return {"ece": error if rated else None, "n": len(rated), "bins": table}


def consistency(rows: list[Scored]) -> dict:
    """
    How much the same case moves between runs: the sample standard
    deviation of its composite. Only runs that asked the model count: an
    answer replayed from the response cache (ADR 0026) is the same by
    construction, and would report a spread of 0 that says nothing.
    """
    by_case: dict[str, list[Scored]] = defaultdict(list)
    for r in rows:
        if r.live:
            by_case[r.case_id].append(r)
    cases = {}
    for case_id, runs in sorted(by_case.items()):
        values = [r.composite for r in runs if r.composite is not None]
        if len(runs) < 2:
            continue
        cases[case_id] = {
            "runs": len(runs),
            "composite_std": statistics.stdev(values) if len(values) >= 2 else None,
            "composites": values,
            "same_decision": len({r.got for r in runs}) == 1,
        }
    spreads = [
        c["composite_std"] for c in cases.values() if c["composite_std"] is not None
    ]
    return {
        "cases": cases,
        "n": len(cases),
        "mean_composite_std": statistics.fmean(spreads) if spreads else None,
        "max_composite_std": max(spreads) if spreads else None,
        "decision_agreement": _rate(
            sum(c["same_decision"] for c in cases.values()), len(cases)
        ),
        "cached_runs_excluded": sum(not r.live for r in rows),
    }


def certifications(rows: list[Scored]) -> dict:
    """Micro-averaged over every labelled case: each certification counts once per run."""
    labelled = [r for r in rows if r.certs_expected is not None]
    tp = sum(len(r.certs_found & r.certs_expected) for r in labelled)  # type: ignore[operator]
    fp = sum(len(r.certs_found - r.certs_expected) for r in labelled)  # type: ignore[operator]
    fn = sum(len(r.certs_expected - r.certs_found) for r in labelled)  # type: ignore[operator]
    precision = _rate(tp, tp + fp)
    recall = _rate(tp, tp + fn)
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision is not None and recall is not None and precision + recall
        else None
    )
    return {
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "true_positive": tp,
        "false_positive": fp,
        "false_negative": fn,
        "n": len(labelled),
        "per_case": {
            r.case_id: {
                "missed": sorted(r.certs_expected - r.certs_found),  # type: ignore[operator]
                "extra": sorted(r.certs_found - r.certs_expected),  # type: ignore[operator]
            }
            for r in labelled
            if r.certs_found != r.certs_expected
        },
    }


def ofac(rows: list[Scored]) -> dict:
    """
    Recall: of the vendors that are sanctioned, how many were not shown as
    clear. Anything but "clear" sends a vendor to manual screening, so it
    counts as caught. False alarms: clear vendors flagged as a (possible)
    match.
    """
    sanctioned = [r for r in rows if r.sanctions_clear is False]
    clear = [r for r in rows if r.sanctions_clear is True]
    missed = [r.case_id for r in sanctioned if r.ofac_status == "clear"]
    alarms = [r.case_id for r in clear if r.ofac_status in OFAC_FLAGGED]
    return {
        "recall": _rate(len(sanctioned) - len(missed), len(sanctioned)),
        "n_sanctioned": len(sanctioned),
        "missed": sorted(missed),
        "false_alarm_rate": _rate(len(alarms), len(clear)),
        "false_alarms": sorted(alarms),
        "not_screened": sorted(
            r.case_id for r in rows if r.ofac_status not in ("clear", *OFAC_FLAGGED)
        ),
        "n_clear": len(clear),
    }


def entity(rows: list[Scored]) -> dict:
    """
    Whether the data is the labelled company's (ADR 0024): the evaluation
    ran as the case's company, the 10-K is that company's CIK (or none when
    it has none), and the financial data names one of its names.
    """
    checks: dict[str, list[bool]] = {
        "company": [],
        "edgar_cik": [],
        "financial_name": [],
    }
    wrong: dict[str, list[str]] = {k: [] for k in checks}

    def check(name: str, ok: bool, case_id: str) -> None:
        checks[name].append(ok)
        if not ok:
            wrong[name].append(case_id)

    for r in rows:
        if r.result_identity is not None:
            check(
                "company",
                r.result_identity.get("company_id") == r.identity.get("company_id"),
                r.case_id,
            )
        expected_cik = r.identity.get("cik")
        if r.edgar_cik is not None or expected_cik is not None:
            check("edgar_cik", _cik(r.edgar_cik) == _cik(expected_cik), r.case_id)
        if r.financial_name:
            names = r.identity.get("names") or [r.identity.get("name", "")]
            ok = any(
                names_match(n, r.financial_name) or names_match(r.financial_name, n)
                for n in names
            )
            check("financial_name", ok, r.case_id)
    all_checks = [ok for values in checks.values() for ok in values]
    return {
        "accuracy": _rate(sum(all_checks), len(all_checks)),
        "n": len(all_checks),
        "by_check": {
            k: {"rate": _rate(sum(v), len(v)), "n": len(v), "wrong": sorted(wrong[k])}
            for k, v in checks.items()
        },
    }


def _cik(value: Any) -> str | None:
    return (
        str(int(value)) if value not in (None, "") and str(value).isdigit() else value
    )


def completeness(rows: list[Scored]) -> dict:
    return {
        "all_agents_scored": _rate(sum(not r.unavailable for r in rows), len(rows)),
        "n": len(rows),
        "runs_with_unavailable": sorted({r.case_id for r in rows if r.unavailable}),
        "runs_with_truncated": sorted({r.case_id for r in rows if r.truncated}),
        "runs_with_fallback": sorted({r.case_id for r in rows if r.fallback}),
    }


def grounding(records: list[dict]) -> dict:
    """
    Share of agent analyses whose figures or sources the input does not
    contain (app/guardrails/grounding.py, ADR 0048). Outputs recorded before
    the check existed carry no "grounding" and are not counted.
    """
    checked = failed = 0
    by_agent: dict[str, list[int]] = {}
    for record in records:
        for name, output in (record.get("agent_results") or {}).items():
            g = (output or {}).get("grounding")
            if not g:
                continue
            checked += 1
            failed += bool(g.get("failed"))
            by_agent.setdefault(name, [0, 0])
            by_agent[name][0] += 1
            by_agent[name][1] += bool(g.get("failed"))
    return {
        "checked": checked,
        "failure_rate": _rate(failed, checked),
        "by_agent": {k: _rate(f, n) for k, (n, f) in sorted(by_agent.items())},
    }


def reviewed_only(labels: dict[str, dict]) -> dict[str, dict]:
    """The labels a person has checked (label_status "reviewed")."""
    return {k: v for k, v in labels.items() if v.get("label_status") == "reviewed"}


def compute(records: list[dict], labels: dict[str, dict]) -> dict:
    rows = [score_record(r, labels) for r in records]
    if not rows:
        raise MetricsError("no run records to score")
    return {
        "records": len(rows),
        "cases": len({r.case_id for r in rows}),
        # Cases scored against a label no person has checked yet
        "draft_label_cases": len({r.case_id for r in rows if not r.reviewed}),
        "live_records": sum(r.live for r in rows),
        "decisions": decisions(rows),
        "composite_range": composite_range(rows),
        "calibration": calibration(rows),
        "consistency": consistency(rows),
        "certifications": certifications(rows),
        "ofac": ofac(rows),
        "entity": entity(rows),
        "completeness": completeness(rows),
        "faithfulness": faithfulness.report(records),
        "grounding": grounding(records),
    }


# ─── Gates ────────────────────────────────────────────────────────────────────


def gates(report: dict, base: dict | None = None) -> tuple[list[str], list[str]]:
    """(failures, not measured): a gate that cannot be measured is named, never passed silently."""
    failures, unmeasured = [], []
    fa = report["decisions"]["false_approve"]
    if fa["n"] == 0:
        unmeasured.append("false APPROVE: no REVIEW or REJECT case in the runs")
    elif fa["count"]:
        failures.append(
            f"false APPROVE on {fa['count']} of {fa['n']} runs: {', '.join(fa['cases'])}"
        )
    if report["decisions"]["labels_present"]["REJECT"] == 0:
        unmeasured.append("false APPROVE on REJECT cases: the runs have no REJECT case")
    recall = report["ofac"]["recall"]
    if recall is None:
        unmeasured.append("OFAC recall: no sanctioned vendor in the runs")
    elif recall < 1.0:
        failures.append(
            f"OFAC recall {recall:.0%}: missed {', '.join(report['ofac']['missed'])}"
        )
    f = report["faithfulness"]
    if not f["outputs_judged"]:
        unmeasured.append("faithfulness: no agent output judged yet (make eval-judge)")
    elif not f["validation"]["validated"]:
        unmeasured.append(
            f"faithfulness gate: the judge is {f['validation']['summary']}"
        )
    elif base is not None:
        head_f, base_f = f["score"], base["faithfulness"]["score"]
        if (
            head_f is not None
            and base_f is not None
            and base_f - head_f > MAX_FAITHFULNESS_DROP + 1e-9
        ):
            failures.append(
                f"faithfulness {head_f:.1%} is {100 * (base_f - head_f):.1f} points below the base ({base_f:.1%})"
            )
    if base is not None:
        head_acc, base_acc = (
            report["decisions"]["accuracy"],
            base["decisions"]["accuracy"],
        )
        if (
            head_acc is not None
            and base_acc is not None
            and base_acc - head_acc > MAX_ACCURACY_DROP + 1e-9
        ):
            failures.append(
                f"accuracy {head_acc:.1%} is {100 * (base_acc - head_acc):.1f} points below the base ({base_acc:.1%})"
            )
    return failures, unmeasured


# ─── Text ─────────────────────────────────────────────────────────────────────


def _pct(value: float | None) -> str:
    return "not measured" if value is None else f"{100 * value:.1f}%"


def _num(value: float | None, digits: int = 2) -> str:
    return "not measured" if value is None else f"{value:.{digits}f}"


HEADLINE: list[tuple[str, tuple[str, ...], str, bool]] = [
    # label, path in the report, format, higher is better
    ("Decision accuracy", ("decisions", "accuracy"), "pct", True),
    ("False APPROVE rate", ("decisions", "false_approve", "rate"), "pct", False),
    ("Composite inside expected range", ("composite_range", "rate"), "pct", True),
    ("Calibration error (ECE)", ("calibration", "ece"), "num", False),
    (
        "Composite spread over runs (mean std)",
        ("consistency", "mean_composite_std"),
        "num",
        False,
    ),
    ("Certification precision", ("certifications", "precision"), "pct", True),
    ("Certification recall", ("certifications", "recall"), "pct", True),
    ("Certification F1", ("certifications", "f1"), "pct", True),
    ("OFAC recall", ("ofac", "recall"), "pct", True),
    ("OFAC false alarm rate", ("ofac", "false_alarm_rate"), "pct", False),
    ("Entity resolution", ("entity", "accuracy"), "pct", True),
    ("All five analyses scored", ("completeness", "all_agents_scored"), "pct", True),
    (
        "Faithfulness: statements supported (judge)",
        ("faithfulness", "score"),
        "pct",
        True,
    ),
    (
        "Outputs with a contradicted statement (judge)",
        ("faithfulness", "contradiction_rate"),
        "pct",
        False,
    ),
    (
        "Analyses failing the grounding check",
        ("grounding", "failure_rate"),
        "pct",
        False,
    ),
]


def _get(report: dict, path: tuple[str, ...]) -> Any:
    value: Any = report
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None  # a report from before the metric existed
        value = value[key]
    return value


def _fmt(value: float | None, kind: str) -> str:
    return _pct(value) if kind == "pct" else _num(value)


def render(
    report: dict,
    base: dict | None = None,
    *,
    verdict: tuple[list[str], list[str]] | None = None,
) -> str:
    """
    The report as Markdown. verdict: the (failures, not measured) to list,
    when the caller decided them over more than this report (the smoke gate
    checks every case the change replayed, the table only those the base
    replayed too); by default gates(report, base).
    """
    d = report["decisions"]
    lines = [
        (
            f"**{_count(report['records'], 'run')} of {_count(report['cases'], 'case')}** "
            f"({report['live_records']} asked the model; the rest replayed from the cache)"
        ),
        "",
    ]
    drafts = report.get("draft_label_cases", 0)
    if drafts:
        lines += [
            (
                f"**{_count(drafts, 'case')} of {report['cases']} scored against draft labels** "
                "(not yet reviewed by a person): these numbers are provisional."
            ),
            "",
        ]
    if base is None:
        lines += ["| Metric | Value |", "|---|---|"]
        for label, path, kind, _ in HEADLINE:
            lines.append(f"| {label} | {_fmt(_get(report, path), kind)} |")
    else:
        lines += ["| Metric | Base | This change | Change |", "|---|---|---|---|"]
        for label, path, kind, higher in HEADLINE:
            b, h = _get(base, path), _get(report, path)
            lines.append(
                f"| {label} | {_fmt(b, kind)} | {_fmt(h, kind)} | {_delta(b, h, kind, higher)} |"
            )
    lines += [
        "",
        "Confusion matrix (rows: label, columns: decision):",
        "",
        "| Label | " + " | ".join([*DECISIONS, NO_DECISION]) + " |",
        "|---|" + "---|" * (len(DECISIONS) + 1),
    ]
    for e, row in d["confusion"].items():
        lines.append(
            f"| {e} | "
            + " | ".join(str(row[g]) for g in [*DECISIONS, NO_DECISION])
            + " |"
        )
    f = report["faithfulness"]
    lines += [
        "",
        (
            f"Faithfulness: {_count(f['outputs_judged'], 'agent output')} judged by "
            f"{f['judge']['model']} ({f['judge']['prompt']}), "
            f"{f['outputs_not_judged']} not judged. Judge {f['validation']['summary']}."
        ),
    ]
    failures, unmeasured = verdict if verdict is not None else gates(report, base)
    lines.append("")
    lines += [f"- **FAIL** {f}" for f in failures] or ["- All gates pass."]
    lines += [f"- **Not measured** {u}" for u in unmeasured]
    return "\n".join(lines) + "\n"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _delta(b: float | None, h: float | None, kind: str, higher: bool) -> str:
    if b is None or h is None:
        return "—"
    diff = h - b
    if abs(diff) < 1e-9:
        return "no change"
    size = f"{100 * diff:+.1f} pts" if kind == "pct" else f"{diff:+.2f}"
    return f"{size} ({'better' if (diff > 0) == higher else 'worse'})"


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "runs", nargs="+", type=Path, help="run folders (tests/eval/runs/<time>)"
    )
    parser.add_argument(
        "--base", nargs="+", type=Path, help="run folders to compare against"
    )
    parser.add_argument("--json", type=Path, help="also write the full report here")
    parser.add_argument(
        "--reviewed-only",
        action="store_true",
        help="score only cases whose label a person has reviewed",
    )
    args = parser.parse_args(argv)
    try:
        labels = load_labels()
        runs, base_runs = (
            load_runs(args.runs),
            load_runs(args.base) if args.base else None,
        )
        if args.reviewed_only:
            labels = reviewed_only(labels)
            runs = [r for r in runs if r["case_id"] in labels]
            if not runs:
                raise MetricsError("no run is of a case with a reviewed label")
            base_runs = (
                [r for r in base_runs if r["case_id"] in labels] if base_runs else None
            )
        report = compute(runs, labels)
        base = compute(base_runs, labels) if base_runs else None
    except MetricsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(render(report, base), end="")
    if args.json:
        args.json.write_text(
            json.dumps({"report": report, "base": base}, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
    failures, _ = gates(report, base)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
