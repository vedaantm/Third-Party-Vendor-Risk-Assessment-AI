"""
The RAG evaluation: one report on what Phase 2b captured, with no model
and no key (ADR 0042).

    make eval-rag

Four parts, each from committed data only:

Retrieval
    The labelled retrieval set (ADR 0037) through the production retrieval,
    scored with RAGAS's ID-based metrics (ADR 0038). Context recall is
    recall@1: the share of the right chunks that reach the prompt, since
    production puts the top chunk of each collection in it.
Tenancy
    The set's tenant queries: a past evaluation of another org, or one the
    query may not see, must never come back. The count must be 0.
Recorded contexts
    Every recorded case's retrieval run again (ADR 0036): how many agents
    would get the context they were recorded with. One that differs means
    the change alters what an agent is asked; its answers must be recorded
    again.
Generation
    RAGAS faithfulness and answer relevancy of GENERATION_CASES, replayed
    and judged from the cache (ADR 0039). Not validated: neither judge
    agrees with the labels yet (ADR 0040), so these numbers are reported,
    never gated.

Writes tests/eval/runs/<UTC time>/rag.json and rag.md. The JSON holds no
time or path, so two runs on the same code are byte-identical. Exit 1 when
a tenant query leaked or a retrieval query failed, else 0.
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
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


rm = _sibling("rag_metrics")  # sets RAGAS_DO_NOT_TRACK before ragas is imported
harness = _sibling("harness")
retrieval = _sibling("retrieval")
retrieval_set = _sibling("retrieval_set")

from app.services import knowledge_base as kb

# The cases ADR 0039 judged; add one after `make eval-rag-judge` judges it
GENERATION_CASES = ("case-006", "case-033")
COLLECTIONS = {kb.BENCHMARKS: "Benchmarks", kb.COMPLIANCE: "Compliance requirements"}


def retrieval_part() -> dict:
    """The labelled set: RAGAS's ID-based metrics, and the tenant queries."""
    body = retrieval_set.run(retrieval_set.load())
    scores = rm.score_retrieval(body)
    t = body["summary"]["tenancy"]
    return {
        "context_recall": {c: scores[c]["all"]["recall@1"] for c in COLLECTIONS},
        "scores": scores,
        "tenancy": {
            "queries": t["queries"],
            "ok": t["ok"],
            # A past evaluation of another org, or one the query may not see
            "cross_tenant": sorted({*t["other_org_returned"], *t["not_allowed_used"]}),
            "errors": t["errors"],
        },
        "errors": body["summary"]["errors"],
    }


async def contexts_part() -> dict:
    """Every recorded case's retrieval again, against what it was recorded with."""
    cases = [
        c
        for c in harness.load_cases().values()
        if harness.snapshot_path(c["id"]).exists()
    ]
    with retrieval.eval_store() as store:
        s = (await harness.retrieval(cases, store))["summary"]
    return {
        "cases": s["cases"],
        "calls": s["calls"],
        "reproduced": s["reproduced"],
        "not_reproduced": s["not_reproduced"],
        "errors": s["errors"],
    }


async def generation_part(cases: tuple[str, ...] = GENERATION_CASES) -> dict:
    """RAGAS's scores of the cases, replayed and judged from the cache only."""
    from app.llm.response_cache import ResponseCache, caching

    rj = _sibling("ragas_judge")
    golden = harness.load_cases()
    replay_cache = harness.ResponseCache(harness.LLM_CACHE, "only")
    judge_cache = ResponseCache(_sibling("faithfulness").LLM_CACHE, "only")
    judge, embeddings = rj.make_judge(), rj.make_embeddings()
    rows: list[dict] = []
    not_replayed: list[str] = []
    for cid in cases:
        try:
            record = await harness.replay(golden[cid], cache=replay_cache)
        except harness.CacheMisses:
            not_replayed.append(cid)  # an agent's answer changed: judge it again
            continue
        with caching(judge_cache):
            rows += await rm.score_generation(
                rm.samples(record, golden[cid]), judge, embeddings
            )
    return {
        "cases": list(cases),
        "summary": rm.summarise_generation(rows),
        "not_judged": [f"{r['case_id']} {r['agent']}" for r in rows if r["error"]],
        "not_replayed": not_replayed,
        "validated": False,
        "why": "neither judge agrees with the labels yet (ADR 0040)",
    }


async def evaluate() -> dict:
    return {
        "retrieval": retrieval_part(),
        "contexts": await contexts_part(),
        "generation": await generation_part(),
    }


def failed(body: dict) -> list[str]:
    """What fails the command: a leak, or a query that could not run."""
    r = body["retrieval"]
    out = [
        f"tenant query {q} returned a past evaluation it must not see"
        for q in r["tenancy"]["cross_tenant"]
    ]
    out += [f"tenant query {q} failed" for q in r["tenancy"]["errors"]]
    out += [
        f"retrieval failed: {e}" for e in [*r["errors"], *body["contexts"]["errors"]]
    ]
    return out


def _f(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def render(body: dict) -> str:
    r, c, g = body["retrieval"], body["contexts"], body["generation"]
    lines = [
        "## RAG evaluation",
        "",
        "### Retrieval (labelled set)",
        "",
        "| Collection | Context recall (R@1) | P@1 | R@3 | Hit@3 | MRR |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for coll, title in COLLECTIONS.items():
        a = r["scores"][coll]["all"]
        lines.append(
            f"| {title} | {_f(a['recall@1'])} | {_f(a['precision@1'])} | {_f(a['recall@3'])} "
            f"| {_f(a['hit@3'])} | {_f(a['mrr'])} |"
        )
    t = r["tenancy"]
    leaks = len(t["cross_tenant"])
    lines += [
        "",
        f"**Cross-tenant results: {leaks}** ({t['ok']} of {t['queries']} tenant queries as allowed).",
        "",
        "### Recorded contexts",
        "",
        (
            f"{c['reproduced']} of {c['calls']} agent retrievals in {c['cases']} recorded cases "
            "get the context they were recorded with."
        ),
    ]
    if c["not_reproduced"]:
        lines += [
            "",
            (
                f"{len(c['not_reproduced'])} differ: those agents would be asked something new, "
                "and their answers must be recorded again (`make eval-smoke`)."
            ),
        ]
    s = g["summary"]["all"]
    lines += [
        "",
        f"### Generation (RAGAS, {', '.join(g['cases'])}): not validated",
        "",
        (
            f"Faithfulness {_f(s['faithfulness'])}, answer relevancy {_f(s['answer_relevancy'])} "
            f"over {s['samples']} agent answers. Reported, never gated: {g['why']}."
        ),
    ]
    if g["not_replayed"] or g["not_judged"]:
        lines += [
            "",
            (
                f"Not measured: {len(g['not_replayed'])} cases no longer replay from the cache, "
                f"{len(g['not_judged'])} answers have no cached judgment (`make eval-rag-judge`)."
            ),
        ]
    problems = failed(body)
    if problems:
        lines += ["", "**Failed:**", *[f"- {p}" for p in problems]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out", type=Path, help="output folder (default: tests/eval/runs/<time>)"
    )
    args = parser.parse_args(argv)
    body = asyncio.run(evaluate())
    out = args.out or harness.RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "rag.json"
    path.write_text(
        json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    report = render(body)
    (out / "rag.md").write_text(report, encoding="utf-8")
    print(report + f"\n-> {path}")
    return 1 if failed(body) else 0


if __name__ == "__main__":
    sys.exit(main())
