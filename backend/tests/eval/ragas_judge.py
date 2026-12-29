"""
The free judge and local embeddings for RAGAS's generation metrics
(ADR 0039), and the run that scores every agent of replay runs.

    make eval-rag-judge RUN=tests/eval/runs/<time>   # CACHE=use (default) or only

The judge is openai/gpt-oss-20b on Groq at low reasoning effort: free,
and not the agents' model (openai/gpt-oss-120b), so no model grades its
own answers. It is the model the Phase 2 judge uses, for the reasons that
judge measured (ADR 0033): the only other free model on this account with
strict structured answers and room for them. Its calls go through the eval
response cache (tests/eval/llm_cache), like the Phase 2 judge's: a sample
judged once is judged the same way, with no model call, ever after.

The embeddings (for answer relevancy) are the MiniLM model Chroma already
uses, run locally: no network after its first download, no key.

A judge's day running out stops the run (exit 75) with what was judged
kept in the cache; running the same command later goes on from there.
"""

import asyncio
import json
import sys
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

JUDGE_MODEL = "openai/gpt-oss-20b"
# As the Phase 2 judge measured on this account: at low effort an answer
# takes 500 to 1,400 tokens, and 3,500 leaves room within the model's
# 8,000 tokens a minute beside a 3,000-token request
JUDGE_EFFORT = "low"
JUDGE_MAX_TOKENS = 3500
MAX_RATE_LIMIT_RETRIES = 3
# Faithfulness asks twice (statements, then verdicts); relevancy once per
# question it generates
REQUESTS_PER_SAMPLE = 2 + rm.RELEVANCY_STRICTNESS
# Everything that decides how the judge answers: scores by another judge
# are not comparable
JUDGE = {
    "model": JUDGE_MODEL,
    "reasoning_effort": JUDGE_EFFORT,
    "max_tokens": JUDGE_MAX_TOKENS,
    "ragas": "0.4.4",
    "relevancy_strictness": rm.RELEVANCY_STRICTNESS,
    "embeddings": "all-MiniLM-L6-v2 (ONNX, local)",
}


def make_judge() -> Any:
    """A RAGAS judge on Groq, through the response cache when one is active."""
    from ragas.llms.base import InstructorBaseRagasLLM

    class GroqJudge(InstructorBaseRagasLLM):
        def __init__(self) -> None:
            self.calls = 0

        def generate(self, prompt: str, response_model: Any) -> Any:
            return asyncio.run(self.agenerate(prompt, response_model))

        async def agenerate(self, prompt: str, response_model: Any) -> Any:
            from langchain_core.messages import HumanMessage

            from app.agents.retry import is_daily_limit, is_rate_limit, rate_limit_wait
            from app.llm.config import get_llm

            llm = get_llm(
                model_id=JUDGE_MODEL,
                max_tokens=JUDGE_MAX_TOKENS,
                reasoning_effort=JUDGE_EFFORT,  # type: ignore[arg-type]
            )
            structured = llm.with_structured_output(
                response_model, method="json_schema", strict=True
            )
            waits = 0
            while True:
                self.calls += 1
                try:
                    answer = await structured.ainvoke([HumanMessage(content=prompt)])
                    return (
                        answer
                        if isinstance(answer, response_model)
                        else response_model.model_validate(answer)
                    )
                except Exception as e:  # sorted: wait and retry, stop, or re-raise
                    wait = rate_limit_wait(e) if is_rate_limit(e) else None
                    if wait is not None and is_daily_limit(e, wait):
                        raise rm.JudgeUnavailable(
                            f"{JUDGE_MODEL} has used its daily requests or tokens; "
                            "what was judged is cached, so run the same command later"
                        ) from e
                    if wait is None or waits == MAX_RATE_LIMIT_RETRIES:
                        raise
                    waits += 1
                    await asyncio.sleep(wait + 1)

    return GroqJudge()


def make_embeddings() -> Any:
    """RAGAS embeddings from the local MiniLM model Chroma uses."""
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2
    from ragas.embeddings.base import BaseRagasEmbedding

    class LocalEmbeddings(BaseRagasEmbedding):
        def __init__(self) -> None:
            super().__init__()
            self._fn = ONNXMiniLM_L6_V2()

        def embed_text(self, text: str, **_: Any) -> list[float]:
            return self.embed_texts([text])[0]

        def embed_texts(self, texts: list[str], **_: Any) -> list[list[float]]:
            return [[float(x) for x in vec] for vec in self._fn(list(texts))]

        async def aembed_text(self, text: str, **_: Any) -> list[float]:
            return self.embed_text(text)

        async def aembed_texts(self, texts: list[str], **_: Any) -> list[list[float]]:
            return self.embed_texts(texts)

    return LocalEmbeddings()


async def judge_runs(
    folders: list[Path],
    cache_mode: str,
    judge: Any = None,
    embeddings: Any = None,
    secure: bool = True,
) -> dict:
    """
    Every agent of every run record in folders, judged. Raises
    rm.JudgeUnavailable when the judge's day is used up (what was judged
    is cached). With cache_mode "only", nothing reaches the model and a
    sample the cache cannot answer is an error row.
    """
    from app.llm import capacity
    from app.llm.response_cache import ResponseCache, caching

    faith = _sibling("faithfulness")
    cases = faith.load_cases()
    cache = ResponseCache(faith.LLM_CACHE, cache_mode)  # type: ignore[arg-type]
    judge = judge if judge is not None else make_judge()
    embeddings = embeddings if embeddings is not None else make_embeddings()
    rows: list[dict] = []
    for path, record in faith.load_records(folders):
        case = cases.get(record.get("case_id"))
        if case is None:
            raise faith.FaithfulnessError(
                f"{path}: {record.get('case_id')!r} is not a golden case"
            )
        found = rm.samples(record, case)
        hold_id = f"ragas-{record['case_id']}"
        hold = capacity.Hold(hold_id, {})
        if secure and cache_mode != "only":
            need = capacity.Need(
                "ragas judge", (JUDGE_MODEL,), REQUESTS_PER_SAMPLE * len(found)
            )
            plan = await capacity.secure([need], hold_id=hold_id)
            if not plan.ok:
                raise rm.JudgeUnavailable(
                    f"not enough {JUDGE_MODEL} capacity now; what was judged is cached "
                    f"(retry in about {int(plan.retry_after // 60) + 1} minutes)"
                )
            hold = plan.hold
        async with capacity.holding(hold):
            with caching(cache):
                rows += await rm.score_generation(found, judge, embeddings)
    stats = cache.stats.as_dict()
    return {
        "judge": JUDGE,
        "summary": rm.summarise_generation(rows),
        "samples": rows,
        "model_calls": {k: stats[k] for k in ("hits", "live", "refused")},
    }


def render(body: dict) -> str:
    s, calls = body["summary"], body["model_calls"]
    lines = [
        "## Generation metrics (RAGAS)",
        "",
        (
            f"Judge: {body['judge']['model']} at {body['judge']['reasoning_effort']} effort; "
            f"model calls: {calls['live']} live, {calls['hits']} from the cache."
        ),
        "",
        "| Agent | Samples | Faithfulness | Answer relevancy | Errors |",
        "| --- | --- | --- | --- | --- |",
    ]
    for agent, m in [*s["by_agent"].items(), ("**all**", s["all"])]:
        lines.append(
            f"| {agent} | {m['samples']} | {rm._f(m['faithfulness'])} | "
            f"{rm._f(m['answer_relevancy'])} | {m['errors']} |"
        )
    failed = [
        f"{r['case_id']} {r['agent']}: {r['error']}"
        for r in body["samples"]
        if r["error"]
    ]
    if failed:
        lines += ["", *[f"- {line}" for line in failed]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    import argparse
    from datetime import UTC, datetime

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("runs", nargs="+", type=Path, help="replay run folders")
    parser.add_argument("--cache", choices=("use", "only"), default="use")
    parser.add_argument(
        "--out", type=Path, help="output folder (default: tests/eval/runs/<time>)"
    )
    args = parser.parse_args(argv)
    faith = _sibling("faithfulness")
    try:
        body = asyncio.run(judge_runs(args.runs, args.cache))
    except rm.JudgeUnavailable as e:
        print(f"stopped: {e}", file=sys.stderr)
        return rm.EXIT_RETRY_LATER
    except faith.FaithfulnessError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    out = args.out or rm.RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "generation.json"
    path.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    report = render(body)
    (out / "generation.md").write_text(report, encoding="utf-8")
    print(report + f"\n-> {path}")
    return 1 if body["summary"]["all"]["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
