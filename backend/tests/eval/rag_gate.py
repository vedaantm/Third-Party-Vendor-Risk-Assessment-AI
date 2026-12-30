"""
The RAG gate (Phase 2b, item 8; ADR 0043).

    make eval-rag-gate                 # this checkout against origin/main
    python tests/eval/rag_gate.py --base <ref> [--report FILE] [--json FILE]

The RAG evaluation (ragas_eval.py, ADR 0042) is run twice: by this
checkout, and by the base commit in a temporary git worktree, with the
base's own code, knowledge base and dependencies. No model is called and
no key is needed: the retrieval runs on throwaway eval stores, and the
RAGAS scores come from the committed cache.

Retrieval is compared query by query. Every labelled query of this
checkout's set that the base's set also asks (the same collection,
industry and agent) is scored on both sides with this checkout's labels,
from each side's own ranking. A delta is then the change in the code and
the knowledge base, never a change in the labels. Queries the base does
not ask are new: they count in this checkout's absolute numbers only.

Gates:
  context recall   a collection's recall@1 more than 5 points below the base
  cross-tenant     any tenant query returns a past evaluation it must not
                   see, or cannot run (absolute: the base does not matter)
  retrieval        a retrieval query fails

Everything else (P@1, R@3, hit@3, MRR, the recorded contexts, RAGAS) is
reported as a delta, not gated. The Markdown report is the RAG section of
the pull request's eval comment.

Exit 0 when every gate passes, 1 when one fails, 2 when the comparison
could not run (a git error, or the base's evaluation crashed).
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _sibling(name: str) -> Any:
    """Another script in tests/eval, loaded by path: they are not a package."""
    import importlib.util

    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(
        f"eval_{name}", EVAL_DIR / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ragas_eval = _sibling("ragas_eval")
rm = _sibling("rag_metrics")
retrieval_set = _sibling("retrieval_set")
smoke = _sibling("smoke")

COLLECTIONS = ragas_eval.COLLECTIONS
MAX_RECALL_DROP = 0.05  # 5 points of context recall, per collection
# Float noise only: 0.6333 - 0.5833 must not count as more than 0.05
_EPS = 1e-9
METRICS = (  # (key in score_rows, column title)
    ("recall@1", "Context recall"),
    ("precision@1", "P@1"),
    ("recall@3", "R@3"),
    ("hit@3", "Hit@3"),
    ("mrr", "MRR"),
)
EXIT_GATE = 1
EXIT_USAGE = 2


class GateError(Exception):
    """The comparison could not run, said in words the operator can act on."""


@dataclass
class Side:
    """One side's RAG evaluation (rag.json) and its labelled-set rows."""

    body: dict
    rows: list[dict]


GATES = ("context recall", "cross-tenant", "retrieval")


@dataclass
class Outcome:
    text: str
    failures: dict[str, list[str]]  # per gate of GATES; empty lists pass
    deltas: dict


# ─── The two sides ────────────────────────────────────────────────────────────


async def head_side() -> Side:
    """This checkout's evaluation, in this process."""
    body = await ragas_eval.evaluate()
    rows = retrieval_set.run(retrieval_set.load())["shared"]
    return Side(body, rows)


def _run(backend: Path, script: str, out: Path, writes: str) -> Path:
    """One of the base's eval scripts, in the base's own environment."""
    env = {**smoke.PLACEHOLDER_ENV, **os.environ, "PYTHONPATH": "."}
    env.pop("VIRTUAL_ENV", None)  # the base's own environment, from its uv.lock
    proc = subprocess.run(
        [
            "uv",
            "run",
            "--locked",
            "--quiet",
            "python",
            f"tests/eval/{script}",
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        cwd=backend,
        env=env,
        check=False,  # the exit code is read just below
    )
    result = out / writes
    # 1 is a verdict (the base leaked or a query failed), not a crash: compare anyway
    if proc.returncode not in (0, 1) or not result.exists():
        tail = "\n".join(proc.stderr.strip().splitlines()[-5:])
        raise GateError(f"the base's {script} failed (exit {proc.returncode}):\n{tail}")
    return result


def base_side(ref: str, out: Path) -> Side:
    """The base commit's evaluation, by its own code in a worktree."""
    try:
        with smoke.base_checkout(ref) as tree:
            backend = tree / "backend"
            for script in ("ragas_eval.py", "retrieval_set.py"):
                if not (backend / "tests" / "eval" / script).exists():
                    raise GateError(
                        f"the base has no tests/eval/{script}: rebase on main"
                    )
            body = json.loads(
                _run(backend, "ragas_eval.py", out / "rag", "rag.json").read_text(
                    encoding="utf-8"
                )
            )
            rows = json.loads(
                _run(
                    backend, "retrieval_set.py", out / "set", "retrieval_set.json"
                ).read_text(encoding="utf-8")
            )["shared"]
    except smoke.SmokeError as e:  # git could not resolve or check out the ref
        raise GateError(str(e)) from e
    return Side(body, rows)


# ─── The comparison ───────────────────────────────────────────────────────────


def _key(row: dict) -> tuple[str, str, str]:
    return (row["collection"], row["industry"], row["agent"])


def _index(rows: list[dict], side: str) -> dict[tuple[str, str, str], dict]:
    out: dict[tuple[str, str, str], dict] = {}
    for r in rows:
        k = _key(r)
        if k in out:
            raise GateError(f"the {side}'s labelled set asks {k} twice")
        out[k] = r
    return out


def paired(head: list[dict], base: list[dict]) -> dict[str, dict]:
    """
    Per collection: the head's labelled queries the base also asks, with
    both rankings scored by the head's labels, and how many were compared.
    """
    h, b = _index(head, "change"), _index(base, "base")
    out = {}
    for coll in COLLECTIONS:
        mine = [r for k, r in h.items() if k[0] == coll and r["relevant"]]
        both = [r for r in mine if _key(r) in b]
        theirs = [{**b[_key(r)], "relevant": r["relevant"]} for r in both]
        out[coll] = {
            "compared": len(both),
            "labelled": len(mine),
            "head": rm.score_rows(both),
            "base": rm.score_rows(theirs),
        }
    return out


def _tenancy(body: dict) -> dict:
    return body["retrieval"]["tenancy"]


def compare(head: Side, base: Side) -> tuple[dict[str, list[str]], dict]:
    """The failures per gate, and every delta the report shows."""
    pairs = paired(head.rows, base.rows)
    failures: dict[str, list[str]] = {g: [] for g in GATES}
    recall = failures["context recall"]
    for coll, title in COLLECTIONS.items():
        p = pairs[coll]
        if not p["compared"]:
            recall.append(
                f"{title}: no labelled query is asked by both sides, so context "
                "recall cannot be compared"
            )
            continue
        drop = p["base"]["recall@1"] - p["head"]["recall@1"]
        if drop > MAX_RECALL_DROP + _EPS:
            recall.append(
                f"{title}: context recall {p['head']['recall@1']:.2f}, "
                f"{100 * drop:.1f} points below the base's {p['base']['recall@1']:.2f} "
                f"(the gate allows {100 * MAX_RECALL_DROP:.0f})"
            )
    t = _tenancy(head.body)  # absolute: a leak fails whatever the base did
    failures["cross-tenant"] += [
        f"tenant query {q} returned a past evaluation it must not see"
        for q in t["cross_tenant"]
    ]
    failures["cross-tenant"] += [
        f"tenant query {q} could not run, so it proves nothing" for q in t["errors"]
    ]
    failures["retrieval"] += [
        f"retrieval failed: {e}"
        for e in [*head.body["retrieval"]["errors"], *head.body["contexts"]["errors"]]
    ]
    deltas = {
        "retrieval": pairs,
        "tenancy": {"head": _tenancy(head.body), "base": _tenancy(base.body)},
        "contexts": {"head": head.body["contexts"], "base": base.body["contexts"]},
        "generation": {
            "head": head.body["generation"]["summary"]["all"],
            "base": base.body["generation"]["summary"]["all"],
        },
    }
    return failures, deltas


# ─── The report ───────────────────────────────────────────────────────────────


def _f(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def _delta(base: float | None, head: float | None) -> str:
    if base is None or head is None:
        return f"{_f(base)} → {_f(head)}"
    d = head - base
    sign = "+" if d > _EPS else "−" if d < -_EPS else "±"
    return f"{_f(base)} → {_f(head)} ({sign}{abs(d):.2f})"


def render(base_sha: str, failures: dict[str, list[str]], deltas: dict) -> str:
    pairs = deltas["retrieval"]
    lines = [
        "## RAG gate",
        "",
        (
            f"The RAG evaluation (`make eval-rag`) by this change and by its base "
            f"(`{base_sha[:7]}`). Retrieval is scored on the labelled queries both "
            "ask, with this change's labels, so a delta is the code or the "
            "knowledge base, not the labels. Each cell is base → this change."
        ),
        "",
        "| Collection | Queries | " + " | ".join(t for _, t in METRICS) + " |",
        "| --- | --- |" + " --- |" * len(METRICS),
    ]
    for coll, title in COLLECTIONS.items():
        p = pairs[coll]
        cells = [_delta(p["base"][k], p["head"][k]) for k, _ in METRICS]
        cells[0] = f"**{cells[0]}**"
        new = p["labelled"] - p["compared"]
        queries = f"{p['compared']}" + (f" (+{new} new)" if new else "")
        lines.append(f"| {title} | {queries} | " + " | ".join(cells) + " |")
    th, tb = deltas["tenancy"]["head"], deltas["tenancy"]["base"]
    lines += [
        "",
        (
            f"**Cross-tenant results: {len(th['cross_tenant'])}** "
            f"({th['ok']} of {th['queries']} tenant queries as allowed; "
            f"base: {tb['ok']} of {tb['queries']})."
        ),
    ]
    if th["queries"] < tb["queries"]:
        lines += [
            "",
            (
                f"The tenant check has fewer queries than the base "
                f"({th['queries']} against {tb['queries']}): review what was removed."
            ),
        ]
    ch, cb = deltas["contexts"]["head"], deltas["contexts"]["base"]
    lines += [
        "",
        (
            f"Recorded contexts: {ch['reproduced']} of {ch['calls']} agent retrievals "
            f"reproduce (base: {cb['reproduced']} of {cb['calls']})."
        ),
    ]
    if ch["not_reproduced"]:
        lines += [
            "",
            (
                f"{len(ch['not_reproduced'])} agents would now get a different context, "
                "so they are asked something new: `make eval-smoke` records their "
                "answers, and the smoke set fails until they are committed."
            ),
        ]
    gh, gb = deltas["generation"]["head"], deltas["generation"]["base"]
    lines += [
        "",
        (
            f"RAGAS (not validated, never gated): faithfulness "
            f"{_delta(gb['faithfulness'], gh['faithfulness'])}, answer relevancy "
            f"{_delta(gb['answer_relevancy'], gh['answer_relevancy'])}. Measured on "
            "the contexts the cases were recorded with, so a retrieval change does "
            "not move them: the table above does."
        ),
        "",
        "| Gate | Fails when | Result |",
        "| --- | --- | --- |",
    ]
    when = {
        "context recall": (
            f"more than {100 * MAX_RECALL_DROP:.0f} points below the base, per collection"
        ),
        "cross-tenant": "a tenant query returns a past evaluation it must not see, or cannot run",
        "retrieval": "a retrieval query fails",
    }
    for g in GATES:
        lines.append(
            f"| {g.capitalize()} | {when[g]} | {'**fail**' if failures[g] else 'pass'} |"
        )
    failed = [f for g in GATES for f in failures[g]]
    if failed:
        lines += ["", "**Failed:**", *[f"- {f}" for f in failed]]
    return "\n".join(lines) + "\n"


# ─── CLI ──────────────────────────────────────────────────────────────────────


def gate(ref: str, out: Path) -> Outcome:
    sha = smoke._git("rev-parse", "--verify", f"{ref}^{{commit}}")
    head = asyncio.run(head_side())
    base = base_side(sha, out)
    failures, deltas = compare(head, base)
    return Outcome(render(sha, failures, deltas), failures, deltas)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", required=True, help="git ref to compare with")
    parser.add_argument("--report", type=Path, help="also write the Markdown here")
    parser.add_argument("--json", type=Path, help="also write the deltas here")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="vendoriq-rag-gate-") as tmp:
        try:
            outcome = gate(args.base, Path(tmp))
        except (GateError, smoke.SmokeError) as e:
            print(f"error: {e}", file=sys.stderr)
            return EXIT_USAGE
    print(outcome.text, end="")
    for path in (args.report, args.json):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
    if args.report:
        args.report.write_text(outcome.text, encoding="utf-8")
    if args.json:
        args.json.write_text(
            json.dumps(
                {"failures": outcome.failures, "deltas": outcome.deltas},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return EXIT_GATE if any(outcome.failures.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
