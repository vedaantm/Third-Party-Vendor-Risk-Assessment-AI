"""
RAG metrics (ADR 0038): retrieval scored against the labelled set, and
the agents' use of the context they were given.

    make eval-retrieval-metrics                 # the labelled set: precision, recall, hit@k, MRR
    make eval-rag-noise CASES="case-006 case-033"   # agent scores with an irrelevant chunk added
    make eval-rag-judge RUN=tests/eval/runs/<time>  # faithfulness and relevancy (ragas_judge.py)

Retrieval (no model):
    For each labelled query of the retrieval test set (ADR 0037), on the
    production ranking: ID-based context precision@k and recall@k (RAGAS's
    definitions: set overlap of the top k with the labelled ids), hit@k (a
    labelled id is in the top k) and MRR (1 / rank of the first labelled
    id). k = 1 is what reaches a prompt today. Queries whose label is
    "none" have no recall; they report how often something still came back.

Generation (a judge and embeddings passed in: ragas_judge.py has the free,
cached ones, ADR 0039):
    faithfulness        RAGAS Faithfulness: the share of the statements in
                        an agent's reasoning and explanation that the
                        context it was given (its analysis request) supports
    answer relevancy    RAGAS AnswerRelevancy: how well the answer
                        addresses the agent's question

Noise sensitivity (the agents' model, through the response cache):
    Each case replays twice: as recorded, and with one irrelevant chunk
    added to every agent's knowledge-base block: the benchmark that ranks
    last for that agent's query, under the vendor's industry header, as a
    retrieval mistake would put it. The score should not move. Reported:
    each agent's score change, and whether the decision changed.

RAGAS's own NoiseSensitivity needs a reference answer per question, which
agent risk scores do not have; the shift is the plan's definition.

RAGAS sends usage analytics unless RAGAS_DO_NOT_TRACK is "true", and reads
the switch once: this module sets it before RAGAS is ever imported.
"""

import os

os.environ["RAGAS_DO_NOT_TRACK"] = "true"  # before any ragas import

import argparse
import asyncio
import json
import math
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import knowledge_base as kb

RUNS = EVAL_DIR / "runs"
KS = (1, 3, 5)
EXIT_RETRY_LATER = 75  # EX_TEMPFAIL, as the harness: not enough model capacity now
# One question per answer (RAGAS's default asks three and averages them):
# a third of the cost, on a free daily budget (ADR 0039)
RELEVANCY_STRICTNESS = 1


class JudgeUnavailable(Exception):
    """The judge's daily limit is used up: stop, keep what was judged (cached)."""


QUESTION = "What is the {agent} risk of {vendor}, and what in the data supports it?"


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


# ─── Retrieval ────────────────────────────────────────────────────────────────
# None where a metric does not apply: precision with nothing retrieved,
# recall, hit and rank with nothing labelled (RAGAS gives NaN there)


def precision_at(ranked: list[str], relevant: Iterable[str], k: int) -> float | None:
    top = set(ranked[:k])
    return len(top & set(relevant)) / len(top) if top else None


def recall_at(ranked: list[str], relevant: Iterable[str], k: int) -> float | None:
    rel = set(relevant)
    return len(set(ranked[:k]) & rel) / len(rel) if rel else None


def hit_at(ranked: list[str], relevant: Iterable[str], k: int) -> float | None:
    rel = set(relevant)
    return float(bool(set(ranked[:k]) & rel)) if rel else None


def reciprocal_rank(ranked: list[str], relevant: Iterable[str]) -> float | None:
    rel = set(relevant)
    if not rel:
        return None
    return next((1 / i for i, chunk in enumerate(ranked, 1) if chunk in rel), 0.0)


def _mean(values: Iterable[float | None]) -> float | None:
    kept = [v for v in values if v is not None and not math.isnan(v)]
    return round(sum(kept) / len(kept), 4) if kept else None


def score_rows(rows: list[dict], ks: tuple[int, ...] = KS) -> dict:
    """Mean metrics over rows of one collection (retrieval_set.run's 'shared')."""
    labelled = [r for r in rows if r["relevant"]]
    unlabelled = [r for r in rows if not r["relevant"]]
    out: dict[str, Any] = {"labelled": len(labelled), "unlabelled": len(unlabelled)}
    for k in ks:
        out[f"precision@{k}"] = _mean(
            precision_at(r["ranked"], r["relevant"], k) for r in labelled
        )
        out[f"recall@{k}"] = _mean(
            recall_at(r["ranked"], r["relevant"], k) for r in labelled
        )
        out[f"hit@{k}"] = _mean(hit_at(r["ranked"], r["relevant"], k) for r in labelled)
        # Label "none": the share of queries where something came back anyway
        out[f"returned_when_none@{k}"] = _mean(
            float(bool(r["ranked"][:k])) for r in unlabelled
        )
    out["mrr"] = _mean(reciprocal_rank(r["ranked"], r["relevant"]) for r in labelled)
    return out


def score_retrieval(body: dict, ks: tuple[int, ...] = KS) -> dict:
    """Every metric, per collection: overall, by group and by kind of name."""
    out = {}
    for coll in (kb.BENCHMARKS, kb.COMPLIANCE):
        rows = [r for r in body["shared"] if r["collection"] == coll]
        groups: dict[str, list[dict]] = defaultdict(list)
        kinds: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            groups[r["group"]].append(r)
            kinds[r["kind"]].append(r)
        out[coll] = {
            "all": score_rows(rows, ks),
            "by_group": {g: score_rows(rs, ks) for g, rs in sorted(groups.items())},
            "by_kind": {k: score_rows(rs, ks) for k, rs in sorted(kinds.items())},
        }
    return out


def _f(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def render_retrieval(scores: dict, ks: tuple[int, ...] = KS) -> str:
    lines = ["## Retrieval metrics", ""]
    for coll, title in (
        (kb.BENCHMARKS, "Benchmarks"),
        (kb.COMPLIANCE, "Compliance requirements"),
    ):
        size = len(kb.BENCHMARK_DOCS if coll == kb.BENCHMARKS else kb.COMPLIANCE_DOCS)
        kk = [k for k in ks if k <= size]
        head = [
            "Group",
            *[f"P@{k}" for k in kk],
            *[f"R@{k}" for k in kk],
            *[f"hit@{k}" for k in kk],
            "MRR",
        ]
        lines += [
            f"### {title}",
            "",
            "| " + " | ".join(head) + " |",
            "|" + " --- |" * len(head),
        ]
        s = scores[coll]
        for name, m in [*s["by_group"].items(), ("**all**", s["all"])]:
            if not m["labelled"]:
                continue
            cells = [
                *[_f(m[f"precision@{k}"]) for k in kk],
                *[_f(m[f"recall@{k}"]) for k in kk],
                *[_f(m[f"hit@{k}"]) for k in kk],
                _f(m["mrr"]),
            ]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
        none = s["all"]
        if none["unlabelled"]:
            lines += [
                "",
                (
                    f"Labelled none ({none['unlabelled']} queries): something came back in "
                    f"{100 * none['returned_when_none@1']:.0f}% of them at k = 1."
                ),
            ]
        lines.append("")
    return "\n".join(lines)


# ─── Generation ───────────────────────────────────────────────────────────────


def samples(record: dict, case: dict) -> list[dict]:
    """
    One sample per agent of a replay run record: its question, its answer
    (reasoning and explanation) and the context it was given (its analysis
    request, rebuilt exactly as the Phase 2 judge rebuilds it).
    """
    contexts = _sibling("faithfulness").contexts(record, case)
    out = []
    for agent, context in contexts.items():
        result = (record.get("agent_results") or {}).get(agent) or {}
        answer = " ".join(
            v
            for v in (result.get("reasoning"), result.get("explanation"))
            if isinstance(v, str) and v.strip()
        )
        out.append(
            {
                "case_id": record["case_id"],
                "agent": agent,
                "user_input": QUESTION.format(
                    agent=agent, vendor=record["vendor_name"]
                ),
                "response": answer,
                "retrieved_contexts": [context],
            }
        )
    return out


async def score_generation(rows: list[dict], llm: Any, embeddings: Any) -> list[dict]:
    """
    RAGAS faithfulness and answer relevancy for each sample. llm is a
    ragas InstructorBaseRagasLLM, embeddings a BaseRagasEmbedding. A sample
    with no answer, or a judge failure, gets None and the reason.
    """
    from ragas.metrics.collections import AnswerRelevancy, Faithfulness

    faithfulness = Faithfulness(llm=llm)
    relevancy = AnswerRelevancy(
        llm=llm, embeddings=embeddings, strictness=RELEVANCY_STRICTNESS
    )
    scored = []
    for s in rows:
        row = {k: s[k] for k in ("case_id", "agent")}
        if not s["response"]:
            scored.append(
                {
                    **row,
                    "faithfulness": None,
                    "answer_relevancy": None,
                    "error": "no answer",
                }
            )
            continue
        try:
            f = await faithfulness.ascore(
                user_input=s["user_input"],
                response=s["response"],
                retrieved_contexts=s["retrieved_contexts"],
            )
            r = await relevancy.ascore(
                user_input=s["user_input"], response=s["response"]
            )
        except JudgeUnavailable:
            raise  # every later sample would fail the same way
        except Exception as e:  # noqa: BLE001 - one sample's judge failure is reported, not fatal
            scored.append(
                {
                    **row,
                    "faithfulness": None,
                    "answer_relevancy": None,
                    "error": f"{type(e).__name__}: {e}",
                }
            )
            continue
        scored.append(
            {
                **row,
                "faithfulness": _num(f.value),
                "answer_relevancy": _num(r.value),
                "error": "",
            }
        )
    return scored


def _num(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else round(v, 4)


def summarise_generation(scored: list[dict]) -> dict:
    by_agent: dict[str, list[dict]] = defaultdict(list)
    for s in scored:
        by_agent[s["agent"]].append(s)

    def part(rows: list[dict]) -> dict:
        return {
            "samples": len(rows),
            "faithfulness": _mean(r["faithfulness"] for r in rows),
            "answer_relevancy": _mean(r["answer_relevancy"] for r in rows),
            "errors": sum(bool(r["error"]) for r in rows),
        }

    return {
        "all": part(scored),
        "by_agent": {a: part(rs) for a, rs in sorted(by_agent.items())},
    }


# ─── Noise sensitivity ────────────────────────────────────────────────────────

RULE = "=" * 50


def with_noise(context: str, noise: str) -> str:
    """context with one more part in its knowledge-base block (or a block of its own)."""
    if not context:
        return (
            "\n\n"
            + RULE
            + "\nKNOWLEDGE BASE CONTEXT (use as benchmarks):\n"
            + RULE
            + "\n"
            + noise
            + "\n"
            + RULE
        )
    end = "\n" + RULE
    if not context.endswith(end):
        raise ValueError("not a knowledge-base block: cannot add noise to it")
    return context[: -len(end)] + "\n\n" + noise + end


async def noise_part(store: kb.Collections, industry: str | None, domain: str) -> str:
    """The benchmark that ranks last for this agent's query, under the vendor's header."""
    got = await kb.retrieve(
        store, "noise", industry, domain, kb.require_org(NOISE_ORG), rank=None
    )
    [bench] = [q for q in got.queries if q.collection == kb.BENCHMARKS]
    farthest = bench.hits[-1].id
    text = next(d["text"] for d in kb.BENCHMARK_DOCS if d["id"] == farthest)
    return f"INDUSTRY BENCHMARKS ({industry}):\n{text}"


NOISE_ORG = "d0000000-0000-4000-8000-0000000000d0"  # no past evaluations


class NoisySource:
    """Answers as inner does, with one irrelevant chunk in every RAG context."""

    def __init__(self, inner: Any, store: kb.Collections):
        self.inner = inner
        self.store = store
        self.added: dict[str, str] = {}  # agent -> the chunk added

    async def financials(self, vendor: Any) -> dict:
        return await self.inner.financials(vendor)

    async def compliance(self, vendor_name: str, industry: str | None) -> dict:
        return await self.inner.compliance(vendor_name, industry)

    async def certifications(self, vendor: Any, step: Any) -> dict:
        return await self.inner.certifications(vendor, step)

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str:
        context = await self.inner.rag_context(vendor_name, industry, domain, org_id)
        noise = await noise_part(self.store, industry, domain)
        self.added[domain] = noise
        return with_noise(context, noise)


def shift(base: dict, noisy: dict) -> dict:
    """How far the noise moved each agent's score, and the decision."""
    agents = {}
    for name, b in (base.get("result", {}).get("agent_scores") or {}).items():
        n = (noisy.get("result", {}).get("agent_scores") or {}).get(name)
        agents[name] = {
            "base": b,
            "noisy": n,
            "delta": None if b is None or n is None else round(n - b, 2),
        }
    rb, rn = base["result"], noisy["result"]
    return {
        "case_id": base["case_id"],
        "agents": agents,
        "composite_delta": round(rn["composite_score"] - rb["composite_score"], 2),
        "decision": [rb["recommendation"], rn["recommendation"]],
        "decision_changed": rb["recommendation"] != rn["recommendation"],
    }


def summarise_noise(shifts: list[dict]) -> dict:
    deltas = [
        abs(a["delta"])
        for s in shifts
        for a in s["agents"].values()
        if a["delta"] is not None
    ]
    return {
        "cases": len(shifts),
        "agent_scores": len(deltas),
        "mean_abs_delta": _mean(deltas),
        "max_abs_delta": max(deltas) if deltas else None,
        "moved_over_5": sum(d > 5 for d in deltas),
        "decisions_changed": [s["case_id"] for s in shifts if s["decision_changed"]],
    }


async def noise_run(
    case_ids: list[str], cache_mode: str, replay: Callable | None = None
) -> dict:
    """Each case replayed as recorded and with noise (the cache answers what it can)."""
    harness = _sibling("harness")
    cases = harness.load_cases()
    cache = harness.ResponseCache(harness.LLM_CACHE, cache_mode)
    replay = replay or harness.replay
    shifts, added = [], {}
    with _sibling("retrieval").eval_store() as store:
        for cid in case_ids:
            base = await replay(cases[cid], cache=cache)
            sources: list[NoisySource] = []

            def wrap(source: Any, _found: list = sources) -> Any:
                _found.append(NoisySource(source, store))
                return _found[-1]

            noisy = await replay(cases[cid], cache=cache, wrap=wrap)
            shifts.append(shift(base, noisy))
            added[cid] = sources[-1].added if sources else {}
    return {"summary": summarise_noise(shifts), "cases": shifts, "noise": added}


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("retrieval", help="score the labelled retrieval set (no model)")
    n = sub.add_parser(
        "noise", help="replay cases with an irrelevant chunk added (model calls)"
    )
    n.add_argument("cases", nargs="+")
    n.add_argument("--cache", choices=("use", "only"), default="use")
    for p in (r, n):
        p.add_argument(
            "--out", type=Path, help="run folder (default: tests/eval/runs/<time>)"
        )
    args = parser.parse_args(argv)
    out = args.out or RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)

    if args.command == "retrieval":
        rset = _sibling("retrieval_set")
        try:
            body = rset.run(rset.load())
        except rset.SetError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        scores = score_retrieval(body)
        path = out / "retrieval_metrics.json"
        path.write_text(
            json.dumps(scores, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        report = render_retrieval(scores)
        (out / "retrieval_metrics.md").write_text(report, encoding="utf-8")
        print(report + f"\n-> {path}")
        return 1 if rset.failed(body) else 0

    harness = _sibling("harness")
    try:
        body = asyncio.run(noise_run(args.cases, args.cache))
    except harness.NotEnoughCapacity as e:
        print(f"stopped: {e}", file=sys.stderr)
        return EXIT_RETRY_LATER
    except harness.CacheMisses as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    path = out / "noise.json"
    path.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    s = body["summary"]
    print(
        f"{s['cases']} case(s), {s['agent_scores']} agent scores: mean |change| {s['mean_abs_delta']}, "
        f"max {s['max_abs_delta']}, {s['moved_over_5']} moved more than 5 points; "
        f"decisions changed: {', '.join(s['decisions_changed']) or 'none'} -> {path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
