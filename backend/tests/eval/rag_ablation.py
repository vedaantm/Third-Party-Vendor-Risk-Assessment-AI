"""
Does RAG help? The golden cases replayed with retrieval off, and with the
top 1, 3 and 5 chunks of each shared collection in the prompt (ADR 0041).

    make eval-rag-ablation            # CACHE=use (default): asks the model for what is missing
    make eval-rag-ablation CACHE=only # no key, no model: the numbers from the committed answers

Settings (a number per agent: 0 is off, k the chunks of each collection):
    k1     production: the context each case was recorded with
    off    no knowledge-base context for any agent
    k3 k5  the top 3 or 5 benchmarks, and of the compliance requirements
           (5 benchmarks and 3 compliance texts exist: k5 is every benchmark)
    off:financial, k3:compliance, ...  one agent changed, the rest at k1

Only k1, off, k3 and k5 ask the model. Each agent sees its own domain's
data and context and nothing of the others', and the meta-agent asks no
model, so a one-agent setting sends exactly requests the other runs sent:
it replays from the cache, through the real pipeline, at no cost. It is
always replayed cache-only, so a miss would show that this does not hold.

Composite variance needs the same case asked again: for VARIANCE_CASES,
k1 and off are asked REPEATS times, each repeat answered from its own
cache folder (ablation/repeat-<n>), never from the first run's answers.

Answers live in tests/eval/ablation/: llm_cache/ (the settings' first
runs, read over the main cache, which is never written) and repeat-<n>/.
`make eval-replay PRUNE=1` therefore never deletes them.

The verdict per agent, fixed before the first run: the setting with the
fewest false APPROVEs, then the highest decision accuracy, then the most
composites inside the expected range. A tie goes to fewer chunks (off,
then k1, k3, k5): retrieval that does not help is turned off. A verdict is
given only when every case of every setting compared ran.

Writes tests/eval/runs/<UTC time>/ablation.json and .md. Exit 75 when the
day's requests ran out first (run it again: what was asked is kept), 1
when a setting failed, 0 when complete.
"""

import argparse
import asyncio
import json
import statistics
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


harness = _sibling("harness")
metrics = _sibling("metrics")
retrieval = _sibling("retrieval")

from app.llm.response_cache import Entry, ResponseCache
from app.orchestrator.pipeline import AGENTS
from app.services import knowledge_base as kb

ABLATION = EVAL_DIR / "ablation"
ABLATION_CACHE = ABLATION / "llm_cache"

# Ten smoke cases (their k1 answers are committed), chosen before the first
# run to cover every industry group and each decision
CASES = (
    "case-006",  # Microsoft, Software, APPROVE
    "case-013",  # Adobe, SaaS, APPROVE
    "case-015",  # Amazon, Cloud, APPROVE
    "case-033",  # VTB Bank, Financial Services, REJECT (sanctions)
    "case-046",  # CareView, Healthcare, REJECT (going concern)
    "case-052",  # Cambium Networks, IT Services, REJECT (covenant breach)
    "case-002",  # Infosys, IT Services, REVIEW (weak growth)
    "case-066",  # Veritone, Software, REVIEW (going-concern near miss)
    "case-100",  # Tata Motors, Manufacturing, REVIEW
    "case-029",  # Boomi, SaaS, REVIEW (no financials)
)
VARIANCE_CASES = ("case-002", "case-046", "case-066")  # near a decision boundary
VARIANCE_SETTINGS = ("k1", "off")
REPEATS = 3
KS = {"off": 0, "k1": 1, "k3": 3, "k5": 5}
LIVE_SETTINGS = ("k1", "off", "k3", "k5")  # k1 is recorded: it asks nothing
CHOICES = ("off", "k1", "k3", "k5")  # the verdict's tie order: fewer chunks first
EXIT_RETRY_LATER = 75  # as the other eval commands: run it again later


class AblationError(Exception):
    pass


def setting(name: str) -> dict[str, int]:
    """The chunks each agent gets under the setting called name."""
    if name in KS:
        return dict.fromkeys(AGENTS, KS[name])
    base, _, agent = name.partition(":")
    if base not in KS or base == "k1" or agent not in AGENTS:
        raise AblationError(
            f"unknown setting {name!r}: one of {', '.join(KS)}, or off|k3|k5:<agent>"
        )
    ks = dict.fromkeys(AGENTS, 1)
    ks[agent] = KS[base]
    return ks


def one_agent_settings() -> list[str]:
    return [f"{base}:{agent}" for agent in AGENTS for base in ("off", "k3", "k5")]


class AblationSource:
    """Answers as inner does, with each agent's context set by ks."""

    def __init__(self, inner: Any, store: kb.Collections, ks: dict[str, int]):
        self.inner = inner
        self.store = store
        self.ks = ks

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)  # financials, compliance, certifications

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str:
        k = self.ks[domain]
        if k == 0:
            return ""
        recorded = await self.inner.rag_context(vendor_name, industry, domain, org_id)
        if k == 1:
            return recorded
        org = kb.require_org(org_id)
        if (
            await kb.retrieve(self.store, vendor_name, industry, domain, org)
        ).context != recorded:
            # k3 and k5 extend what was recorded: a store that ranks
            # differently would compare another context, not more of it
            raise AblationError(
                f"{vendor_name} {domain}: the eval store does not reproduce the "
                "recorded context (make eval-retrieval shows which)"
            )
        return (
            await kb.retrieve(self.store, vendor_name, industry, domain, org, top_k=k)
        ).context


class LayeredCache(ResponseCache):
    """Answers from root, then from under (read-only); stores only in root."""

    def __init__(self, root: Path, mode: str, under: Path | None = None):
        super().__init__(root, mode)  # type: ignore[arg-type]
        self.under = ResponseCache(under, "use") if under is not None else None

    def lookup(self, key: str, request: dict) -> Entry | None:
        found = super().lookup(key, request)
        if found is None and self.under is not None and self.mode != "refresh":
            found = self.under.lookup(key, request)
            if found is not None:
                self.stats.hits += 1
                self.used.add(key)
        return found


def cache_for(run: int, mode: str) -> LayeredCache:
    if run == 1:
        return LayeredCache(ABLATION_CACHE, mode, under=harness.LLM_CACHE)
    return LayeredCache(ABLATION / f"repeat-{run}", mode)  # a fresh answer per repeat


def row(record: dict, name: str, run: int) -> dict:
    """What the comparison needs of one run."""
    result = record["result"]
    return {
        "case_id": record["case_id"],
        "setting": name,
        "run": run,
        "expected": record["expected"]["expected_recommendation"],
        "recommendation": result.get("recommendation"),
        "composite": result.get("composite_score"),
        "agent_scores": result.get("agent_scores") or {},
        "unavailable": result.get("unavailable_agents") or [],
        "model_calls": record.get("model_calls", {}),
        "record": record,
    }


async def run_once(
    case: dict, name: str, run: int, store: kb.Collections, cache_mode: str
) -> dict:
    """
    One case under one setting. Replayed cache-only first (no capacity
    held, no model); asked only for what is missing, then replayed
    cache-only again, so a run counts only when every answer is kept.
    """
    ks = setting(name)

    def wrap(source: Any) -> Any:
        return AblationSource(source, store, ks)

    async def replay(mode: str) -> dict:
        return await harness.replay(case, cache=cache_for(run, mode), wrap=wrap)

    try:
        return row(await replay("only"), name, run)
    except harness.CacheMisses:
        if cache_mode == "only" or ":" in name:
            raise
    await replay("use")  # raises harness.NotEnoughCapacity before any call
    return row(await replay("only"), name, run)


class Pending(Exception):
    """The day's requests ran out: the rest waits for the next run."""


async def ablate(
    cache_mode: str,
    cases: tuple[str, ...] = CASES,
    variance_cases: tuple[str, ...] = VARIANCE_CASES,
    repeats: int = REPEATS,
) -> dict:
    """Every setting over cases; whatever cannot be had now is listed as pending."""
    golden = harness.load_cases()
    rows: list[dict] = []
    pending: list[str] = []
    failed: list[str] = []
    plan = [(cid, name, 1) for cid in cases for name in LIVE_SETTINGS]
    plan += [
        (cid, name, r)
        for r in range(2, repeats + 1)
        for cid in variance_cases
        for name in VARIANCE_SETTINGS
    ]
    stop = ""
    with retrieval.eval_store() as store:
        for cid, name, run in plan:
            what = f"{cid} {name} run {run}"
            if stop:
                pending.append(what)
                continue
            try:
                rows.append(await run_once(golden[cid], name, run, store, cache_mode))
            except harness.NotEnoughCapacity as e:
                stop = f"not enough capacity: {e}"
                pending.append(what)
            except harness.CacheMisses:
                if cache_mode == "use":
                    stop = "some answers could not be had (the day's limit): run again"
                pending.append(what)
        # One-agent settings: free once the case's full settings ran
        complete = {
            cid
            for cid in cases
            if {(cid, n) for n in LIVE_SETTINGS}
            <= {(r["case_id"], r["setting"]) for r in rows if r["run"] == 1}
        }
        for cid in cases:
            for name in one_agent_settings():
                if cid not in complete:
                    pending.append(f"{cid} {name} run 1")
                    continue
                try:
                    rows.append(await run_once(golden[cid], name, 1, store, "only"))
                except harness.CacheMisses as e:
                    # The independence the one-agent settings rest on did not hold
                    failed.append(f"{cid} {name}: {e}")
    return summarise(rows, cases, pending, failed, stop)


# ─── The comparison ───────────────────────────────────────────────────────────


def _score(rows: list[dict], labels: dict[str, dict]) -> dict:
    scored = [metrics.score_record(r["record"], labels) for r in rows]
    d = metrics.decisions(scored)
    c = metrics.composite_range(scored)
    agents = {a: _mean([r["agent_scores"].get(a) for r in rows]) for a in AGENTS}
    return {
        "n": len(rows),
        "accuracy": d["accuracy"],
        "correct": d["correct"],
        "false_approve": d["false_approve"]["count"],
        "false_approve_cases": d["false_approve"]["cases"],
        "in_range": c["inside"],
        "mean_points_outside": round(c["mean_points_outside"], 2),
        "agent_means": agents,
        "decisions": {r["case_id"]: r["recommendation"] for r in rows},
        "composites": {r["case_id"]: r["composite"] for r in rows},
    }


def _mean(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if isinstance(v, (int, float))]
    return round(statistics.fmean(nums), 2) if nums else None


def _key(s: dict) -> tuple:
    """Better first: fewer false APPROVEs, more correct, more in range."""
    return (s["false_approve"], -s["correct"], -s["in_range"])


def verdict(by_setting: dict[str, dict], agent: str) -> dict:
    """The setting this agent should use, and why."""
    names = {c: (c if c == "k1" else f"{c}:{agent}") for c in CHOICES}
    missing = [n for n in names.values() if n not in by_setting]
    if missing:
        return {"choice": None, "why": f"not measured yet: {', '.join(missing)}"}
    ranked = sorted(
        CHOICES, key=lambda c: (_key(by_setting[names[c]]), CHOICES.index(c))
    )
    best = ranked[0]
    base, top = by_setting["k1"], by_setting[names[best]]
    if best == "k1":
        why = "production is best or tied with more chunks"
    elif _key(top) == _key(base):
        why = f"{best} ties production on every measure; fewer chunks win a tie"
    else:
        why = f"{best} beats production: " + (
            f"false APPROVEs {base['false_approve']} -> {top['false_approve']}, "
            f"correct {base['correct']} -> {top['correct']}, "
            f"in range {base['in_range']} -> {top['in_range']}"
        )
    return {"choice": best, "why": why}


def variance(rows: list[dict]) -> dict:
    """The composite's spread over repeated runs, per variance case and setting."""
    out: dict[str, dict] = {}
    for name in VARIANCE_SETTINGS:
        by_case: dict[str, list[dict]] = {}
        for r in rows:
            if r["setting"] == name:
                by_case.setdefault(r["case_id"], []).append(r)
        cases = {}
        for cid, runs in sorted(by_case.items()):
            if len(runs) < 2:
                continue
            values = [r["composite"] for r in sorted(runs, key=lambda r: r["run"])]
            nums = [v for v in values if v is not None]
            cases[cid] = {
                "runs": len(runs),
                "composites": values,
                "std": round(statistics.stdev(nums), 2) if len(nums) >= 2 else None,
                "same_decision": len({r["recommendation"] for r in runs}) == 1,
            }
        spreads = [c["std"] for c in cases.values() if c["std"] is not None]
        out[name] = {
            "cases": cases,
            "mean_std": round(statistics.fmean(spreads), 2) if spreads else None,
            "same_decision": sum(c["same_decision"] for c in cases.values()),
            "n": len(cases),
        }
    return out


def summarise(
    rows: list[dict],
    cases: tuple[str, ...],
    pending: list[str],
    failed: list[str],
    stop: str,
) -> dict:
    labels = metrics.load_labels()
    first = [r for r in rows if r["run"] == 1]
    names = sorted({r["setting"] for r in first}, key=_order)
    by_setting = {}
    incomplete = {}
    for name in names:
        got = [r for r in first if r["setting"] == name]
        if {r["case_id"] for r in got} == set(cases):
            by_setting[name] = _score(got, labels)
        else:
            incomplete[name] = len(got)
    live = sum(r["model_calls"].get("live", 0) for r in rows)
    return {
        "cases": list(cases),
        "settings": by_setting,
        "incomplete_settings": incomplete,
        "verdicts": {a: verdict(by_setting, a) for a in AGENTS},
        "variance": variance(rows),
        "pending": pending,
        "failed": failed,
        "stopped": stop,
        "runs": len(rows),
        "model_calls_live": live,
    }


def _order(name: str) -> tuple:
    base, _, agent = name.partition(":")
    return (bool(agent), AGENTS.index(agent) if agent else -1, CHOICES.index(base))


def _p(v: float | None) -> str:
    return "-" if v is None else f"{v:.0%}"


def render(s: dict) -> str:
    lines = [
        "## Does RAG help? (retrieval ablation)",
        "",
        (
            f"{len(s['cases'])} cases; {s['runs']} runs, {s['model_calls_live']} model calls "
            "asked in this run."
        ),
        "",
        "| Setting | Correct | Accuracy | False APPROVE | Composite in range |"
        " Points outside | " + " | ".join(AGENTS) + " |",
        "| --- | --- | --- | --- | --- | --- | "
        + " | ".join("---" for _ in AGENTS)
        + " |",
    ]
    for name, m in s["settings"].items():
        means = " | ".join(
            "-" if m["agent_means"][a] is None else f"{m['agent_means'][a]:.1f}"
            for a in AGENTS
        )
        lines.append(
            f"| {name} | {m['correct']}/{m['n']} | {_p(m['accuracy'])} | "
            f"{m['false_approve']} | {m['in_range']}/{m['n']} | {m['mean_points_outside']} | {means} |"
        )
    lines += [
        "",
        "**Verdict per agent** (fewest false APPROVEs, then most correct, then most in range; ties to fewer chunks):",
        "",
    ]
    for agent, v in s["verdicts"].items():
        lines.append(f"- {agent}: **{v['choice'] or 'not yet'}**: {v['why']}")
    lines += ["", "**Composite variance** (the same case asked again):", ""]
    for name, v in s["variance"].items():
        lines.append(
            f"- {name}: mean standard deviation {v['mean_std'] if v['mean_std'] is not None else '-'} "
            f"points over {v['n']} cases; same decision every run in {v['same_decision']} of {v['n']}."
        )
    if s["stopped"]:
        lines += ["", f"Stopped: {s['stopped']}."]
    if s["pending"]:
        lines += ["", f"Pending ({len(s['pending'])} runs): run it again later."]
    if s["failed"]:
        lines += ["", "Failed:", *[f"- {f}" for f in s["failed"]]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cache", choices=("use", "only"), default="use")
    parser.add_argument(
        "--out", type=Path, help="output folder (default: tests/eval/runs/<time>)"
    )
    args = parser.parse_args(argv)
    try:
        summary = asyncio.run(ablate(args.cache))
    except AblationError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    out = args.out or harness.RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "ablation.json"
    path.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    report = render(summary)
    (out / "ablation.md").write_text(report, encoding="utf-8")
    print(report + f"\n-> {path}")
    if summary["failed"]:
        return 1
    return EXIT_RETRY_LATER if summary["pending"] else 0


if __name__ == "__main__":
    sys.exit(main())
