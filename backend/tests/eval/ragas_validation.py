"""
RAGAS's faithfulness judge against the labelled examples and the Phase 2
judge (ADR 0040): is RAGAS faithfulness a number to trust?

    make ragas-agreement LABELLED_BY=person   # or model; CACHE=use (default) or only

The 30 examples and their statement labels are the Phase 2 judge's
validation set (tests/eval/faithfulness/: examples.json, labels.csv). Two
comparisons, both through the free judge of ADR 0039 and the eval
response cache:

Statement level
    RAGAS's verdict step (its NLI prompt, as Faithfulness sends it) on
    exactly the labelled statements of each example, against the example's
    context. RAGAS says 1 (supported) or 0; 0 reads as "unsupported". The
    agreement is computed by the Phase 2 judge's own code
    (faithfulness.agreement): kappa on "supported or not" with its 95%
    interval, the problems caught, and every disagreement. The same
    verdicts are compared with the Phase 2 judge's, from the cache.

Output level
    RAGAS's whole Faithfulness score of each example, with its own
    statement splitting (what `make eval-rag-judge` reports), against the
    share of the example's statements the labels call supported, and
    against the Phase 2 judge's share: Spearman's rank correlation and the
    mean absolute difference.

RAGAS faithfulness is trusted only when all of these hold (the Phase 2
judge's bar, plus one for the score itself):
    - a person wrote the labels, and labelled every statement;
    - statement kappa >= 0.60, the person flagged >= 5 statements, and
      RAGAS caught >= 80% of them;
    - output-level Spearman with the labels >= 0.60.
Labels written by a model are reported the same way, but they only show
how two models agree, so they never validate. Answer relevancy has no
labels at all: it is reported, never trusted.

Writes tests/eval/runs/<UTC time>/ragas_validation.json and .md. The
statement verdicts (30 requests) run first and the whole scores (60) after,
each only when the judge's capacity covers it: 20b allows 100 requests a
day, so the scores may be left pending. Exit 75 when anything is left
(what was judged is cached: run it again later), 1 when a call failed.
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
rj = _sibling("ragas_judge")
faith = _sibling("faithfulness")

MIN_SPEARMAN = 0.60  # chosen before the first run, as the kappa bar is
SUPPORTED, UNSUPPORTED = faith.SUPPORTED, faith.UNSUPPORTED


# ─── RAGAS on the examples ────────────────────────────────────────────────────


def _statements(example: dict) -> list[str]:
    return [s["text"] for s in example["statements"]]


def _unjudged(example: dict, why: str = "RAGAS gave no verdict") -> list[dict]:
    return [{"verdict": faith.UNJUDGED, "reason": why} for _ in example["statements"]]


async def verdicts(example: dict, judge: Any) -> list[dict]:
    """RAGAS's verdict on each labelled statement, in order ('unjudged' if it lost count)."""
    from ragas.metrics.collections.faithfulness.util import (
        NLIStatementInput,
        NLIStatementOutput,
        NLIStatementPrompt,
    )

    texts = _statements(example)
    prompt = NLIStatementPrompt().to_string(
        NLIStatementInput(context=example["context"], statements=texts)
    )
    answer = await judge.agenerate(prompt, NLIStatementOutput)
    if len(answer.statements) != len(texts):
        # Which verdict is whose cannot be known: none is guessed
        return _unjudged(example, "RAGAS returned a different number of verdicts")
    return [
        {"verdict": SUPPORTED if v.verdict else UNSUPPORTED, "reason": v.reason}
        for v in answer.statements
    ]


async def score(example: dict, judge: Any) -> float | None:
    """RAGAS's whole faithfulness score of the example's answer (its own statements)."""
    from ragas.metrics.collections import Faithfulness

    result = await Faithfulness(llm=judge).ascore(
        user_input=rm.QUESTION.format(
            agent=example["agent"], vendor=example["vendor_name"]
        ),
        response=" ".join(_statements(example)),
        retrieved_contexts=[example["context"]],
    )
    return rm._num(result.value)


# ─── Comparing ────────────────────────────────────────────────────────────────


def share(verdicts_: list[str]) -> float | None:
    """The share of judged statements that are supported."""
    judged = [v for v in verdicts_ if v != faith.UNJUDGED]
    return (
        round(sum(v == SUPPORTED for v in judged) / len(judged), 4) if judged else None
    )


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1  # ties share the mean rank
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman's rank correlation; None for fewer than 3 pairs or a constant side."""
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    if not sx or not sy:
        return None
    return round(
        sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True)) / (sx * sy), 4
    )


def compare(pairs: list[tuple[float | None, float | None]]) -> dict:
    kept = [(a, b) for a, b in pairs if a is not None and b is not None]
    return {
        "pairs": len(kept),
        "spearman": spearman([a for a, _ in kept], [b for _, b in kept]),
        "mean_abs_diff": round(sum(abs(a - b) for a, b in kept) / len(kept), 4)
        if kept
        else None,
    }


def judges_agree(a: dict[str, list[dict]], b: dict[str, list[dict]]) -> dict:
    """Statement-level agreement of two judges on 'supported or not'."""
    pairs = [
        (faith._binary(x["verdict"]), faith._binary(y["verdict"]))
        for ex in a
        for x, y in zip(a[ex], b.get(ex, []), strict=False)
        if faith.UNJUDGED not in (x["verdict"], y["verdict"])
    ]
    if not pairs:
        return {"statements": 0, "observed": None, "kappa": None}
    k = faith.labelling.cohen_kappa(pairs, faith.BINARY)
    return {
        "statements": len(pairs),
        "observed": round(k.observed, 4),
        "kappa": None if k.kappa is None else round(k.kappa, 4),
    }


async def phase2_verdicts(examples: list[dict]) -> tuple[dict[str, list[dict]], str]:
    """The Phase 2 judge's verdicts, from the cache only: it is never called here."""
    from app.llm.response_cache import ResponseCacheMiss

    out: dict[str, list[dict]] = {}
    for ex in examples:
        try:
            out.update(await faith.judge_examples([ex], "only"))
        except ResponseCacheMiss:
            continue  # reported below, never guessed
    missing = len(examples) - len(out)
    note = (
        f"the Phase 2 judge's verdicts for {missing} of {len(examples)} examples are not "
        "in the cache (make judge-agreement records them)"
        if missing
        else ""
    )
    return out, note


def trusted(result: dict) -> tuple[bool, list[str]]:
    """Whether RAGAS faithfulness may be trusted, and every reason it may not."""
    s = result["statement_level"]
    reasons = []
    if s["labelled_by"] != "person":
        reasons.append(
            "the labels were written by a model: only a person's labels validate"
        )
    if not s["complete"]:
        reasons.append(
            f"{s['labelled']} of {s['statements_total']} statements are labelled"
        )
    if "agreement" not in s:
        reasons.append("none of the statements is labelled")
    else:
        kappa = s["agreement"]["kappa"]
        if kappa is None or kappa < faith.MIN_KAPPA:
            reasons.append(f"statement kappa {kappa} is below {faith.MIN_KAPPA}")
        p = s["problems"]
        if p["flagged_by_person"] < faith.MIN_PROBLEMS:
            reasons.append(
                f"the labels flag {p['flagged_by_person']} statements, fewer than {faith.MIN_PROBLEMS}"
            )
        if p["recall"] is None or p["recall"] < faith.MIN_PROBLEM_RECALL:
            reasons.append(
                f"RAGAS caught {p['recall']} of the flagged statements, below {faith.MIN_PROBLEM_RECALL}"
            )
    if result["output_level_pending"]:
        reasons.append(
            f"the output level is not measured yet: {result['output_level_pending']}"
        )
    if result["verdicts_not_cached"]:
        reasons.append(
            f"the statement verdicts of {result['verdicts_not_cached']} examples are "
            "not in the cache yet (run with CACHE=use)"
        )
    if result["errors"]:
        reasons.append(f"{len(result['errors'])} RAGAS calls failed")
    rho = result["output_level"]["ragas_vs_labels"]["spearman"]
    if rho is None or rho < MIN_SPEARMAN:
        reasons.append(
            f"output-level Spearman with the labels {rho} is below {MIN_SPEARMAN}"
        )
    return not reasons, reasons


async def validate(
    cache_mode: str,
    labelled_by: str,
    judge: Any = None,
    secure: bool = True,
    examples: list[dict] | None = None,
    labels: dict[tuple[str, int], str | None] | None = None,
) -> dict:
    """
    Both comparisons over the examples (default: the 30 of Phase 2 and
    their labels). Raises rm.JudgeUnavailable when the statement verdicts
    cannot be had now.
    """
    from app.llm import capacity
    from app.llm.response_cache import ResponseCache, ResponseCacheMiss, caching

    examples = examples if examples is not None else faith.load_examples()
    labels = labels if labels is not None else faith.read_labels(faith.LABELS, examples)
    judge = judge if judge is not None else rj.make_judge()
    cache = ResponseCache(faith.LLM_CACHE, cache_mode)  # type: ignore[arg-type]
    ragas: dict[str, list[dict]] = {}
    scores: dict[str, float | None] = {ex["id"]: None for ex in examples}
    errors: list[str] = []
    uncached: dict[str, int] = {
        "verdicts": 0,
        "score": 0,
    }  # CACHE=only: not recorded yet

    async def attempt(ex: dict, step: str, call: Any, failed: Any) -> Any:
        try:
            return await call(ex, judge)
        except rm.JudgeUnavailable:
            raise  # the day is over: stop, what was judged is cached
        except ResponseCacheMiss:
            uncached[step] += 1  # not a failure: no answer was ever recorded
            return failed(ex)
        except Exception as e:  # noqa: BLE001 - one bad answer is reported, not fatal
            errors.append(f"{ex['id']} {step}: {type(e).__name__}: {str(e)[:200]}")
            return failed(ex)

    async def hold_for(step: str, requests: int) -> tuple[Any, str]:
        """Capacity for one step's requests, or why there is none now."""
        if not secure or cache_mode == "only":
            return capacity.Hold(f"ragas-validation-{step}", {}), ""
        need = capacity.Need(f"ragas {step}", (rj.JUDGE_MODEL,), requests)
        plan = await capacity.secure([need], hold_id=f"ragas-validation-{step}")
        if plan.ok:
            return plan.hold, ""
        return None, (
            f"not enough {rj.JUDGE_MODEL} capacity now for the {step} "
            f"({requests} requests); retry in about {int(plan.retry_after // 60) + 1} minutes"
        )

    # The statement verdicts first, one call per example: the bar is on them
    hold, short = await hold_for("statement verdicts", len(examples))
    if hold is None:
        raise rm.JudgeUnavailable(short)
    async with capacity.holding(hold):
        with caching(cache):
            for ex in examples:
                ragas[ex["id"]] = await attempt(ex, "verdicts", verdicts, _unjudged)
    # Then the whole scores, two calls each: a short day leaves them pending
    hold, pending = await hold_for("whole scores", 2 * len(examples))
    if hold is not None:
        try:
            async with capacity.holding(hold):
                with caching(cache):
                    for ex in examples:
                        scores[ex["id"]] = await attempt(
                            ex, "score", score, lambda _: None
                        )
        except rm.JudgeUnavailable as e:
            pending = str(e)
    if uncached["score"]:
        pending = (
            f"{uncached['score']} of {len(examples)} whole scores are not in the cache "
            "yet (run with CACHE=use to judge them)"
        )
    if pending:
        scores = dict.fromkeys(scores)  # a part of the scores would bias the comparison
    phase2, phase2_note = await phase2_verdicts(examples)
    statement = faith.agreement(examples, labels, ragas, labelled_by)
    statement.setdefault("labelled_by", labelled_by)  # absent when nothing is labelled
    statement["ragas_judged"] = sum(
        v["verdict"] != faith.UNJUDGED for vs in ragas.values() for v in vs
    )
    # RAGAS says only yes or no: "contradicted" against its "unsupported" is agreement
    statement["disagreements"] = [
        d
        for d in statement.get("disagreements", [])
        if faith._binary(d["label"]) != faith._binary(d["judge"])
    ]
    label_share = {
        ex["id"]: share(
            [labels[(ex["id"], s["n"])] or faith.UNJUDGED for s in ex["statements"]]
        )
        for ex in examples
        if all(labels[(ex["id"], s["n"])] for s in ex["statements"])
    }
    phase2_share = {k: share([v["verdict"] for v in vs]) for k, vs in phase2.items()}
    ids = [ex["id"] for ex in examples]
    stats = cache.stats.as_dict()
    result = {
        "judge": rj.JUDGE,
        "examples": len(examples),
        "statement_level": statement,
        "ragas_vs_phase2_judge": judges_agree(ragas, phase2) if phase2 else None,
        "phase2_note": phase2_note,
        "output_level": {
            "ragas_vs_labels": compare([(scores[i], label_share.get(i)) for i in ids]),
            "ragas_vs_phase2_judge": compare(
                [(scores[i], phase2_share.get(i)) for i in ids]
            ),
            "phase2_judge_vs_labels": compare(
                [(phase2_share.get(i), label_share.get(i)) for i in ids]
            ),
        },
        "per_example": [
            {
                "example": i,
                "ragas_score": scores[i],
                "ragas_statement_share": share([v["verdict"] for v in ragas[i]]),
                "label_share": label_share.get(i),
                "phase2_share": phase2_share.get(i),
            }
            for i in ids
        ],
        "model_calls": {k: stats[k] for k in ("hits", "live", "refused")},
        "errors": errors,
        "output_level_pending": pending,
        "verdicts_not_cached": uncached["verdicts"],
    }
    ok, reasons = trusted(result)
    result["trusted"] = ok
    result["not_trusted_because"] = reasons
    return result


def _f(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def render(r: dict) -> str:
    s = r["statement_level"]
    a, p = s.get("agreement"), s.get("problems")
    o = r["output_level"]
    lines = [
        "## RAGAS faithfulness: validation",
        "",
        (
            f"Judge: {r['judge']['model']} ({r['judge']['reasoning_effort']} effort). "
            f"{r['examples']} examples, {s['labelled']} labelled statements, labels by a {s['labelled_by']}. "
            f"RAGAS model calls: {r['model_calls']['live']} live, {r['model_calls']['hits']} from the cache."
        ),
        "",
        "**Statement level** (RAGAS's verdict on each labelled statement):",
        "",
        (
            f"- RAGAS judged {s['ragas_judged']} of {s['labelled']} statements "
            "(one it did not judge counts as a disagreement)."
        ),
    ]
    if s["ragas_judged"] and a and p:
        lines += [
            (
                f"- Agreement with the labels: {a['observed']:.0%}, kappa {_f(a['kappa'])} "
                f"(95% interval {_f(a['low'])} to {_f(a['high'])}; the bar is {faith.MIN_KAPPA})."
            ),
            (
                f"- Flagged by the labels: {p['flagged_by_person']}; caught by RAGAS: {p['caught_by_judge']} "
                f"(recall {_f(p['recall'])}, the bar is {faith.MIN_PROBLEM_RECALL}); "
                f"flagged by RAGAS: {p['flagged_by_judge']} (precision {_f(p['precision'])})."
            ),
        ]
    else:
        lines.append("- Agreement with the labels: not measured.")
    v2 = r["ragas_vs_phase2_judge"]
    lines.append(
        f"- Agreement with the Phase 2 judge: {v2['observed']:.0%}, kappa {_f(v2['kappa'])} "
        f"on {v2['statements']} statements."
        if v2 and v2["statements"]
        else f"- Phase 2 judge: {r['phase2_note'] or 'no comparable verdicts'}."
    )
    if v2 and r["phase2_note"]:
        lines.append(f"- Note: {r['phase2_note']}.")
    lines += [
        "",
        "**Output level** (each example's whole score):",
        "",
        *(
            [f"Pending: {r['output_level_pending']}.", ""]
            if r["output_level_pending"]
            else []
        ),
        "| Pair | Examples | Spearman | Mean abs. difference |",
        "| --- | --- | --- | --- |",
    ]
    for key, name in (
        ("ragas_vs_labels", "RAGAS score vs labels"),
        ("ragas_vs_phase2_judge", "RAGAS score vs Phase 2 judge"),
        ("phase2_judge_vs_labels", "Phase 2 judge vs labels"),
    ):
        c = o[key]
        lines.append(
            f"| {name} | {c['pairs']} | {_f(c['spearman'])} | {_f(c['mean_abs_diff'])} |"
        )
    lines += ["", f"**Trusted: {'yes' if r['trusted'] else 'no'}.**"]
    lines += [f"- {why}" for why in r["not_trusted_because"]]
    if r["errors"]:
        lines += ["", "Failed RAGAS calls:", *[f"- {e}" for e in r["errors"]]]
    lines += ["", "Answer relevancy has no labels: reported, never trusted."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--labelled-by", choices=faith.LABELLERS, required=True)
    parser.add_argument("--cache", choices=("use", "only"), default="use")
    parser.add_argument(
        "--out", type=Path, help="output folder (default: tests/eval/runs/<time>)"
    )
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(validate(args.cache, args.labelled_by))
    except rm.JudgeUnavailable as e:
        print(f"stopped: {e}", file=sys.stderr)
        return rm.EXIT_RETRY_LATER
    except faith.FaithfulnessError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    out = args.out or rm.RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "ragas_validation.json"
    path.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    report = render(result)
    (out / "ragas_validation.md").write_text(report, encoding="utf-8")
    print(report + f"\n-> {path}")
    if result["output_level_pending"] or result["verdicts_not_cached"]:
        return rm.EXIT_RETRY_LATER  # written so far; run it again for the rest
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
