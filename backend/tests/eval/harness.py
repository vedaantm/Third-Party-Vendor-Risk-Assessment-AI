"""
The eval harness: record each golden case's input once, then replay it
(ADR 0022).

    make eval-record CASES="case-001 case-004"   # live collectors -> snapshots
    make eval-check                              # every snapshot loads and matches its case
    make eval-replay CASES=case-001              # snapshot -> the real agents -> a run file

record  runs the real collectors (yfinance, EDGAR, OFAC, the web, the
        certification judge, Chroma) for a case, with no certification
        cache, and saves every call and its answer in
        tests/eval/snapshots/<case>.json. An existing snapshot is kept
        unless --force: a snapshot is the case's fixed input.
check   needs no network and no model.
replay  feeds a snapshot through the production pipeline (collect, then
        assess) with the real agents. It spends about 10 requests of the
        primary model per case, secured first (ADR 0021): when the account
        cannot cover a case, the run stops and says when to retry.
        Results go to tests/eval/runs/<UTC time>/, never to a database.
"""

import argparse
import asyncio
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


async def record(
    case: dict, *, force: bool = False, root: Path = SNAPSHOTS, live: Any = None
) -> Path:
    path = snapshot_path(case["id"], root)
    if path.exists() and not force:
        raise HarnessError(
            f"{path} exists: a snapshot is the case's fixed input. "
            "Pass --force to record it again."
        )
    vendor = vendor_of(case)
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
    await pipeline.collect(source, vendor, case["client_profile"], EVAL_ORG)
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


async def replay(case: dict, *, root: Path = SNAPSHOTS, secure: bool = True) -> dict:
    """One case through the production pipeline, from its snapshot. Returns the run record."""
    from app.llm import capacity
    from app.services import evaluation_capacity

    snap = load_snapshot(case, root)
    started = time.monotonic()
    collected = await pipeline.collect(
        ReplaySource(snap), vendor_of(case), case["client_profile"], EVAL_ORG
    )
    evaluation_id = f"eval-{case['id']}-{uuid.uuid4().hex[:8]}"
    hold = capacity.Hold(evaluation_id, {})
    if secure:
        # Only the agents spend requests: certifications come from the snapshot
        agents_need = evaluation_capacity.needs()[0]
        plan = await capacity.secure([agents_need], hold_id=evaluation_id)
        if not plan.ok:
            raise NotEnoughCapacity(evaluation_capacity.refusal(plan), plan.retry_after)
        hold = plan.hold
    async with capacity.holding(hold):
        outcome = await pipeline.assess(
            collected,
            case["vendor_name"],
            case["client_profile"],
            DEFAULT_WEIGHTS,
            evaluation_id,
        )
    return {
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
    for name in ("record", "check", "replay"):
        p = sub.add_parser(name)
        p.add_argument("cases", nargs="*", help="case ids, e.g. case-001")
        p.add_argument("--all", action="store_true", help="every golden case")
        if name == "record":
            p.add_argument(
                "--force", action="store_true", help="replace existing snapshots"
            )
        if name == "replay":
            p.add_argument(
                "--out", type=Path, help="run folder (default: tests/eval/runs/<time>)"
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
        for case in chosen:
            print(f"recording {case['id']} ({case['vendor_name']}) ...", flush=True)
            print(f"  wrote {await record(case, force=args.force)}")
        return 0

    if args.command == "check":
        problems = await check(chosen)
        for line in problems:
            print(f"error: {line}", file=sys.stderr)
        print(
            f"{len(chosen) - len(problems)} of {len(chosen)} snapshots replay cleanly"
        )
        return 1 if problems else 0

    out = args.out or RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for case in chosen:
        print(f"replaying {case['id']} ({case['vendor_name']}) ...", flush=True)
        try:
            run = await replay(case)
        except NotEnoughCapacity as e:
            print(f"stopped: {e}", file=sys.stderr)
            return EXIT_RETRY_LATER
        got, want = (
            run["result"]["recommendation"],
            run["expected"]["expected_recommendation"],
        )
        print(
            f"  {got} (expected {want}), composite {run['result']['composite_score']}"
            f" -> {write_run(run, out)}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
