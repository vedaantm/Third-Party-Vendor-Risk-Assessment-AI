"""
The injection classifier on every recorded case's outside text (ADR 0046).

    make eval-guard                 # records missing verdicts (needs the model)
    make eval-guard CACHE=only      # from the committed verdicts only

Runs each snapshot through pipeline.collect, as a replay does, so exactly
the news and certification evidence an evaluation would screen are scored.
Records every score in prompt_guard_verdicts.json, which replays and CI read
instead of the model, and reports what the threshold would drop: on real
vendors' text that is a false alarm, so the report lists each one.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))


def _sibling(name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


class _Recording:
    """Verdicts that also remember each text's score, for the report."""

    def __init__(self, verdicts):
        self.verdicts = verdicts
        self.seen: dict[str, float] = {}

    @property
    def model_id(self) -> str:
        return self.verdicts.model_id

    def scores(self, texts):
        scores = self.verdicts.scores(texts)
        self.seen.update(zip(texts, scores, strict=True))
        return scores


async def run(mode: str) -> int:
    harness = _sibling("harness")
    from app.guardrails import prompt_guard
    from app.orchestrator import pipeline
    from app.settings import settings

    verdicts = prompt_guard.Verdicts(harness.GUARD_VERDICTS, mode)  # type: ignore[arg-type]
    recording = _Recording(verdicts)
    cases = [
        c
        for c in harness.load_cases().values()
        if harness.snapshot_path(c["id"]).exists()
    ]
    flagged: list[tuple[str, dict]] = []
    with prompt_guard.classifying(recording):
        for case in cases:
            snap = harness.load_snapshot(case)
            collected = await pipeline.collect(
                harness.ReplaySource(snap),
                harness.vendor_of(case),
                case["client_profile"],
                harness.EVAL_ORG,
            )
            for finding in (collected.injection or {}).get("findings", []):
                flagged.append((case["id"], finding))
    verdicts.save()

    scores = sorted(recording.seen.values())
    threshold = settings.prompt_guard_threshold
    print(f"Model: {verdicts.model_id}")
    print(
        f"{len(cases)} cases, {len(scores)} distinct passages scored; threshold {threshold}"
    )
    if scores:
        top = scores[-5:]
        print(
            f"Scores: median {statistics.median(scores):.4f}, "
            f"99th percentile {scores[int(0.99 * (len(scores) - 1))]:.4f}, "
            f"highest {', '.join(f'{s:.4f}' for s in reversed(top))}"
        )
    print(f"Dropped at the threshold: {len(flagged)} passage(s)")
    for case_id, f in flagged:
        print(f"  {case_id} {f['source']} ({f['where']}) {f['score']}: {f['excerpt']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cache", choices=("use", "only"), default="use")
    args = parser.parse_args(argv)
    return asyncio.run(run(args.cache))


if __name__ == "__main__":
    raise SystemExit(main())
