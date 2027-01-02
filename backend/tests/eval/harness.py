"""
The eval harness: record each golden case's input once, then replay it
(ADR 0022).

    make eval-record CASES="case-001 case-004"   # live collectors -> snapshots
    make eval-check                              # every snapshot loads and matches its case
    make eval-replay CASES=case-001              # snapshot -> the real agents -> a run file
    make eval-replay ALL=1 CACHE=only            # the same, every answer from the cache

record  runs the real collectors (yfinance, EDGAR, OFAC, the web, the
        certification judge, Chroma) for a case, with no certification
        cache, and saves every call and its answer in
        tests/eval/snapshots/<case>.json. An existing snapshot is kept
        unless --force: a snapshot is the case's fixed input. --missing
        records only the cases with no snapshot yet, so a long recording
        resumes where it stopped.

        It secures the certification judge's requests first, and stops
        when the account cannot cover the next case (exit 75: try again
        later). A case whose sources were not all read (the judge, the
        CSA STAR registry or the OFAC list unavailable) is not saved:
        that input would be frozen into every later eval.
check   needs no network and no model.
replay  feeds a snapshot through the production pipeline (collect, then
        assess) with the real agents. It spends about 10 requests of the
        primary model per case, secured first (ADR 0021): when the account
        cannot cover a case, the run stops and says when to retry.
        Results go to tests/eval/runs/<UTC time>/, never to a database.

        The agents' model calls go through the response cache in
        tests/eval/llm_cache/ (ADR 0026): a request answered before is
        answered the same way again, without a model call. --cache picks
        the mode: use (default; a miss calls the model and is stored),
        only (a miss fails the case: no model, no capacity needed),
        refresh (ask the model again and replace the answers) or off.
        --prune, with --all, deletes the entries no case used.
        --retrieval adds, to each run file, what retrieval returns for
        every agent (see retrieval below).
retrieval
        for every agent of each case: the retrieval query, the collection,
        every chunk ranked with its distance, which chunks reached the
        prompt, and whether retrieval today still gives the context the
        snapshot recorded (tests/eval/retrieval.py, ADR 0036). No model and
        no key; writes tests/eval/runs/<UTC time>/retrieval.json. Exit 1
        when a context is not reproduced or a query failed.
"""

import argparse
import asyncio
import contextlib
import json
import subprocess
import sys
import time
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.llm.response_cache import MODES, ResponseCache, caching
from app.orchestrator import pipeline
from app.orchestrator.sources import (
    LiveSource,
    RecordingSource,
    ReplaySource,
    Snapshot,
    SnapshotError,
)
from app.services.companies.identity import VendorIdentity

GOLDEN = EVAL_DIR / "golden_dataset.json"
SNAPSHOTS = EVAL_DIR / "snapshots"
RUNS = EVAL_DIR / "runs"
LLM_CACHE = EVAL_DIR / "llm_cache"
# The prompt-injection classifier's scores of every replayed passage
# (ADR 0046), so a replay and CI need no model
GUARD_VERDICTS = EVAL_DIR / "prompt_guard_verdicts.json"
CACHE_CHOICES = (*MODES, "off")
# Evals run as their own organisation: no client's past evaluations reach
# the RAG context, and nothing an eval does is stored for anyone
EVAL_ORG = "e0000000-0000-4000-8000-00000000e7a1"
DEFAULT_WEIGHTS = {
    "financial": 0.30,
    "compliance": 0.25,
    "operational": 0.20,
    "reputation": 0.10,
    "strategic": 0.15,
}
EXIT_RETRY_LATER = 75  # EX_TEMPFAIL: not enough model capacity now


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


class HarnessError(Exception):
    """A problem with the cases or snapshots, said in words the operator can act on."""


# ─── Cases ────────────────────────────────────────────────────────────────────


def load_cases(path: Path = GOLDEN) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    default_profile = data["_metadata"]["default_client_profile"]
    cases: dict[str, dict] = {}
    for case in data["cases"]:
        if case["id"] in cases:
            raise HarnessError(f"{path}: case id {case['id']} appears twice")
        cases[case["id"]] = {
            **case,
            "client_profile": case.get("client_profile", default_profile),
        }
    return cases


def pick(cases: dict[str, dict], ids: list[str], every: bool) -> list[dict]:
    if every:
        return list(cases.values())
    if not ids:
        raise HarnessError("name the cases (e.g. case-001), or pass --all")
    unknown = [i for i in ids if i not in cases]
    if unknown:
        raise HarnessError(f"no such case: {', '.join(unknown)}")
    return [cases[i] for i in dict.fromkeys(ids)]


def vendor_of(case: dict) -> VendorIdentity:
    """
    The company the case evaluates, as the golden dataset fixes it (ADR
    0024): stored whole, so recording and replay need no directory database.
    """
    try:
        vendor = VendorIdentity.from_dict(case["vendor_identity"])
    except (KeyError, TypeError, ValueError) as e:
        raise HarnessError(f"{case['id']}: no valid vendor_identity ({e})") from e
    if vendor.name != case["vendor_name"]:
        raise HarnessError(
            f"{case['id']}: vendor_identity is named {vendor.name!r}, "
            f"the case {case['vendor_name']!r}"
        )
    return vendor


def snapshot_path(case_id: str, root: Path = SNAPSHOTS) -> Path:
    return root / f"{case_id}.json"


def load_snapshot(case: dict, root: Path = SNAPSHOTS) -> Snapshot:
    """The case's snapshot, refused if it was recorded for anything else."""
    snap = Snapshot.load(snapshot_path(case["id"], root))
    problems = []
    if snap.case_id != case["id"]:
        problems.append(f"case_id {snap.case_id!r}")
    if snap.vendor_name != case["vendor_name"]:
        problems.append(
            f"vendor {snap.vendor_name!r} (the case says {case['vendor_name']!r})"
        )
    if snap.identity != vendor_of(case).as_dict():
        problems.append(f"company {snap.identity.get('company_id')!r}")
    if snap.client_profile != case["client_profile"]:
        problems.append("a different client profile")
    if snap.org_id != EVAL_ORG:
        problems.append(f"org {snap.org_id!r}")
    if problems:
        raise SnapshotError(
            f"{case['id']}: the snapshot was recorded for {'; '.join(problems)}; record it again"
        )
    return snap


def code_version() -> str:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            cwd=BACKEND_DIR,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--", "app"],
            capture_output=True,
            text=True,
            check=True,
            cwd=BACKEND_DIR,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ─── record ───────────────────────────────────────────────────────────────────


def incomplete(collected: pipeline.Collected) -> list[str]:
    """Why a recording is not a fair input: [] when every source was read."""
    from app.services.certs.judge import UNCHECKED

    reasons = []
    certs = collected.certifications or {}
    if UNCHECKED in (certs.get("uncertain") or []):
        reasons.append("the certification judge was unavailable")
    for source in certs.get("sources_unavailable") or []:
        reasons.append(f"{source} was unavailable")
    if (collected.compliance_data or {}).get("ofac_status") == "unavailable":
        reasons.append("the OFAC SDN list could not be loaded")
    return reasons


async def record(
    case: dict,
    *,
    force: bool = False,
    root: Path = SNAPSHOTS,
    live: Any = None,
    secure: bool = True,
) -> Path:
    from app.llm import capacity
    from app.services import evaluation_capacity

    path = snapshot_path(case["id"], root)
    if path.exists() and not force:
        raise HarnessError(
            f"{path} exists: a snapshot is the case's fixed input. "
            "Pass --force to record it again."
        )
    vendor = vendor_of(case)
    hold = capacity.Hold(f"record-{case['id']}", {})
    if secure:
        # Only the certification judge asks a model while collecting
        judge_need = evaluation_capacity.needs()[1]
        plan = await capacity.secure([judge_need], hold_id=f"record-{case['id']}")
        if not plan.ok:
            raise NotEnoughCapacity(evaluation_capacity.refusal(plan), plan.retry_after)
        hold = plan.hold
    snap = Snapshot(
        case_id=case["id"],
        vendor_name=case["vendor_name"],
        identity=vendor.as_dict(),
        client_profile=case["client_profile"],
        org_id=EVAL_ORG,
        recorded_at=_now(),
        code_version=code_version(),
    )
    # No certification cache: what today's code finds, not an older run's result
    source = RecordingSource(live or LiveSource(), snap)
    async with capacity.holding(hold):
        collected = await pipeline.collect(
            source, vendor, case["client_profile"], EVAL_ORG
        )
    reasons = incomplete(collected)
    if reasons:
        raise IncompleteRecording(
            f"{case['id']} not saved: {'; '.join(reasons)}. Record it again later."
        )
    snap.save(path)
    return path


# ─── check ────────────────────────────────────────────────────────────────────


async def check(cases: list[dict], root: Path = SNAPSHOTS) -> list[str]:
    """Problems, one line each; empty when every case replays its snapshot cleanly."""
    problems = []
    for case in cases:
        try:
            snap = load_snapshot(case, root)
            # The pipeline's questions must all be answered by the snapshot
            await pipeline.collect(
                ReplaySource(snap),
                vendor_of(case),
                case["client_profile"],
                EVAL_ORG,
            )
        except (SnapshotError, HarnessError) as e:
            problems.append(str(e))
    return problems


# ─── replay ───────────────────────────────────────────────────────────────────


class NotEnoughCapacity(Exception):
    def __init__(self, detail: str, retry_after: int):
        super().__init__(detail)
        self.retry_after = retry_after


class IncompleteRecording(Exception):
    """A source could not be read while recording, so the snapshot was not saved."""


class CacheMisses(Exception):
    """--cache only: the case needed answers the cache does not hold."""


def guard_verdicts(cache: ResponseCache | None, root: Path = SNAPSHOTS) -> Any:
    """
    The recorded classifier verdicts, in the mode the response cache is in;
    None when PROMPT_GUARD is off, so a replay screens exactly when
    production would. Snapshots elsewhere keep their verdicts beside them.
    """
    from app.guardrails import prompt_guard
    from app.settings import settings

    if settings.prompt_guard == "off":
        return None
    only = cache is not None and cache.mode == "only"
    path = GUARD_VERDICTS if root == SNAPSHOTS else root / GUARD_VERDICTS.name
    return prompt_guard.Verdicts(path, "only" if only else "use")


async def replay(
    case: dict,
    *,
    root: Path = SNAPSHOTS,
    secure: bool = True,
    cache: ResponseCache | None = None,
    store: Any = None,
    wrap: Any = None,
) -> dict:
    """
    One case through the production pipeline, from its snapshot. Returns
    the run record; with store (retrieval.eval_store), its "retrieval"
    traces each agent's retrieval. wrap(source) -> source changes what the
    pipeline is given (rag_metrics' noise run adds an irrelevant chunk).
    """
    from app.llm import capacity
    from app.services import evaluation_capacity

    if cache is not None and cache.mode == "only":
        secure = False  # no model call can happen, so nothing to reserve
    snap = load_snapshot(case, root)
    started = time.monotonic()
    source: Any = ReplaySource(snap)
    if store is not None:
        source = _sibling("retrieval").TracingSource(source, store)
    if wrap is not None:
        source = wrap(source)
    from app.guardrails import prompt_guard

    verdicts = guard_verdicts(cache, root)
    try:
        with prompt_guard.classifying(verdicts) if verdicts else _no_cache():
            collected = await pipeline.collect(
                source, vendor_of(case), case["client_profile"], EVAL_ORG
            )
    except prompt_guard.VerdictMiss as e:
        raise CacheMisses(f"{case['id']}: {e}") from e
    if verdicts:
        verdicts.save()
    evaluation_id = f"eval-{case['id']}-{uuid.uuid4().hex[:8]}"
    hold = capacity.Hold(evaluation_id, {})
    if secure:
        # Only the agents spend requests: certifications come from the snapshot
        agents_need = evaluation_capacity.needs()[0]
        plan = await capacity.secure([agents_need], hold_id=evaluation_id)
        if not plan.ok:
            raise NotEnoughCapacity(evaluation_capacity.refusal(plan), plan.retry_after)
        hold = plan.hold
    before = cache.stats.as_dict() if cache else None
    async with capacity.holding(hold):
        with caching(cache) if cache else _no_cache():
            outcome = await pipeline.assess(
                collected,
                case["vendor_name"],
                case["client_profile"],
                DEFAULT_WEIGHTS,
                evaluation_id,
                # Nothing reaches the model, so nothing to space out
                pace=not (cache and cache.mode == "only"),
            )
    calls = _calls_since(before, cache) if cache else {"mode": "off"}
    if calls.get("refused"):
        # The agents turn a failed call into a missing analysis; a replay
        # from the cache must instead say it was not one
        raise CacheMisses(
            f"{case['id']}: {calls['refused']} model call(s) have no stored answer "
            "(a prompt or snapshot changed); replay with --cache use"
        )
    record_ = {
        "case_id": case["id"],
        "vendor_name": case["vendor_name"],
        "expected": {
            k: case.get(k)
            for k in (
                "expected_recommendation",
                "expected_composite_score_range",
                "expected_certs",
                "expected_sanctions_clear",
            )
        },
        "result": outcome.response,
        "agent_results": outcome.agent_results,
        "snapshot": {
            "recorded_at": snap.recorded_at,
            "code_version": snap.code_version,
        },
        "run": {
            "at": _now(),
            "code_version": code_version(),
            "seconds": round(time.monotonic() - started, 1),
        },
        "collected": asdict(collected),
        "model_calls": calls,
    }
    if store is not None:
        record_["retrieval"] = _traces(source)
    return record_


def _traces(source: Any) -> list[dict]:
    """The TracingSource's traces, under any wrappers."""
    while not hasattr(source, "traces"):
        source = source.inner
    return source.traces


# ─── retrieval ────────────────────────────────────────────────────────────────


async def retrieval(cases: list[dict], store: Any, root: Path = SNAPSHOTS) -> dict:
    """Every agent's retrieval for each case, from its snapshot: no model call."""
    traced = _sibling("retrieval")
    by_case = {}
    for case in cases:
        source = traced.TracingSource(ReplaySource(load_snapshot(case, root)), store)
        await pipeline.collect(
            source, vendor_of(case), case["client_profile"], EVAL_ORG
        )
        by_case[case["id"]] = source.traces
    return {
        "code_version": code_version(),
        "summary": traced.summary(by_case),
        "cases": by_case,
    }


@contextlib.contextmanager
def _no_cache():
    yield


def _calls_since(before: dict, cache: ResponseCache) -> dict:
    """This case's share of the cache's counts."""
    after = cache.stats.as_dict()
    by_model = {
        m: n - before["live_by_model"].get(m, 0)
        for m, n in after["live_by_model"].items()
        if n - before["live_by_model"].get(m, 0)
    }
    return {
        "mode": cache.mode,
        **{k: after[k] - before[k] for k in ("hits", "live", "refused", "unreadable")},
        "live_by_model": by_model,
    }


def write_run(record_: dict, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{record_['case_id']}.json"
    path.write_text(
        json.dumps(record_, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    return path


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("record", "check", "replay", "retrieval"):
        p = sub.add_parser(name)
        p.add_argument("cases", nargs="*", help="case ids, e.g. case-001")
        p.add_argument("--all", action="store_true", help="every golden case")
        if name == "record":
            p.add_argument(
                "--force", action="store_true", help="replace existing snapshots"
            )
            p.add_argument(
                "--missing",
                action="store_true",
                help="only cases with no snapshot yet (resume a long recording)",
            )
        if name in ("replay", "retrieval"):
            p.add_argument(
                "--out", type=Path, help="run folder (default: tests/eval/runs/<time>)"
            )
        if name == "replay":
            p.add_argument(
                "--retrieval",
                action="store_true",
                help="trace each agent's retrieval in the run files",
            )
            p.add_argument(
                "--cache",
                choices=CACHE_CHOICES,
                default="use",
                help="model response cache mode (default: use)",
            )
            p.add_argument(
                "--prune",
                action="store_true",
                help="with --all: delete cache entries no case used",
            )
    args = parser.parse_args(argv)

    try:
        cases = load_cases()
        chosen = pick(
            cases, args.cases, args.all or args.command == "check" and not args.cases
        )
        return asyncio.run(_run(args, chosen))
    except (HarnessError, SnapshotError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


async def _run(args: argparse.Namespace, chosen: list[dict]) -> int:
    if args.command == "record":
        if args.missing:
            chosen = [c for c in chosen if not snapshot_path(c["id"]).exists()]
            print(f"{len(chosen)} case(s) have no snapshot yet", flush=True)
        failed = 0
        for case in chosen:
            print(f"recording {case['id']} ({case['vendor_name']}) ...", flush=True)
            try:
                print(f"  wrote {await record(case, force=args.force)}")
            except NotEnoughCapacity as e:
                print(f"stopped: {e}", file=sys.stderr)
                return EXIT_RETRY_LATER
            except IncompleteRecording as e:
                print(f"error: {e}", file=sys.stderr)
                failed += 1
        return 1 if failed else 0

    if args.command == "retrieval":
        skipped = []
        if args.all:
            # Every recorded case; a named case without one is still an error
            skipped = [c["id"] for c in chosen if not snapshot_path(c["id"]).exists()]
            chosen = [c for c in chosen if c["id"] not in skipped]
        with _sibling("retrieval").eval_store() as store:
            body = await retrieval(chosen, store)
        body["summary"]["no_snapshot"] = skipped
        out = args.out or RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        out.mkdir(parents=True, exist_ok=True)
        path = out / "retrieval.json"
        path.write_text(
            json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        s = body["summary"]
        if skipped:
            print(f"{len(skipped)} case(s) have no snapshot yet: {' '.join(skipped)}")
        for line in s["errors"]:
            print(f"error: query failed: {line}", file=sys.stderr)
        for line in s["not_reproduced"]:
            print(
                f"error: {line}: retrieval today differs from the snapshot",
                file=sys.stderr,
            )
        print(
            f"{s['reproduced']} of {s['calls']} agent retrievals in {s['cases']} case(s) "
            f"reproduce the recorded context -> {path}"
        )
        return 1 if s["errors"] or s["not_reproduced"] else 0

    if args.command == "check":
        problems = await check(chosen)
        for line in problems:
            print(f"error: {line}", file=sys.stderr)
        print(
            f"{len(chosen) - len(problems)} of {len(chosen)} snapshots replay cleanly"
        )
        return 1 if problems else 0

    if args.prune and (not args.all or args.cache == "off"):
        raise HarnessError(
            "--prune needs --all and a cache: it keeps what every case used"
        )
    cache = None if args.cache == "off" else ResponseCache(LLM_CACHE, args.cache)
    with contextlib.ExitStack() as stack:
        store = None
        if args.retrieval:
            store = stack.enter_context(_sibling("retrieval").eval_store())
        return await _replay_all(args, chosen, cache, store)


async def _replay_all(
    args: argparse.Namespace,
    chosen: list[dict],
    cache: ResponseCache | None,
    store: Any,
) -> int:
    out = args.out or RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    failed = 0
    for case in chosen:
        print(f"replaying {case['id']} ({case['vendor_name']}) ...", flush=True)
        try:
            run = await replay(case, cache=cache, store=store)
        except NotEnoughCapacity as e:
            print(f"stopped: {e}", file=sys.stderr)
            return EXIT_RETRY_LATER
        except CacheMisses as e:
            print(f"error: {e}", file=sys.stderr)
            failed += 1
            continue
        got, want = (
            run["result"]["recommendation"],
            run["expected"]["expected_recommendation"],
        )
        calls = run["model_calls"]
        source = (
            f"{calls['hits']} from cache, {calls['live']} live"
            if cache
            else "cache off"
        )
        print(
            f"  {got} (expected {want}), composite {run['result']['composite_score']}"
            f" [{source}] -> {write_run(run, out)}"
        )
    if failed:
        return 1
    if args.prune and cache:
        removed = cache.prune()
        print(
            f"pruned {len(removed)} cache entr{'y' if len(removed) == 1 else 'ies'} no case used"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
