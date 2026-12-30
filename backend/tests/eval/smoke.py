"""
The eval smoke set and its gate (Phase 2, item 9; ADR 0034).

    make eval          # the smoke set from the committed cache: no key, no model, same numbers every run
    make eval-smoke    # the same against main: the metric diff a prompt change must show

The 20 cases of smoke.json are replayed twice, through the production
pipeline, from their snapshots:

  head  by this checkout;
  base  by the base commit (default origin/main), checked out in a
        temporary git worktree and answered from this checkout's response
        cache only (it never calls the model).

metrics.py then scores both over the cases both replayed, and the gates
of docs/evals.md decide: no false APPROVE, OFAC recall 100%, accuracy no
more than 3 points below the base.

In CI the head is replayed from the committed cache only (--cache only): a
pull request never calls the model. A change that asks the model anything
new (an edited prompt, a new snapshot) fails until its author runs make
eval-smoke, which asks the model for what the cache lacks, and commits the
new files in tests/eval/llm_cache/. The diff of those files is the change
in what the model was asked and said, reviewable like code.

--all-recorded replays every golden case that has a snapshot instead (the
nightly run), reporting the cases the cache cannot answer rather than
failing on them.
"""

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
REPO_DIR = BACKEND_DIR.parent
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

SMOKE = EVAL_DIR / "smoke.json"
SMOKE_SIZE = 20
MARKER = "<!-- vendoriq-eval-smoke -->"  # the PR comment the workflow updates
EXIT_GATE = 1
EXIT_USAGE = 2
EXIT_RETRY_LATER = harness.EXIT_RETRY_LATER
# A replay from the cache asks no model and opens no database, but the
# settings still require these; a placeholder is never sent anywhere
PLACEHOLDER_ENV = {
    "GROQ_API_KEY": "replay-only-no-key",
    "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
}


class SmokeError(Exception):
    """A smoke set or run that cannot be used, said in words the operator can act on."""


# ─── The set ──────────────────────────────────────────────────────────────────


def load_smoke(path: Path = SMOKE) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ids = [c["id"] for c in data["cases"]]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SmokeError(f"{path}: not a smoke set ({e})") from e
    if len(set(ids)) != len(ids):
        raise SmokeError(f"{path}: a case appears twice")
    return ids


def recorded(cases: dict[str, dict], root: Path = harness.SNAPSHOTS) -> list[str]:
    """Every golden case with a snapshot, in dataset order (the nightly set)."""
    return [c for c in cases if harness.snapshot_path(c, root).exists()]


# ─── Head: this checkout ──────────────────────────────────────────────────────


@dataclass
class Replayed:
    folder: Path
    records: list[dict] = field(default_factory=list)
    missing: dict[str, str] = field(
        default_factory=dict
    )  # case -> why it was not replayed
    live: int = 0  # model calls made (not from the cache)
    hits: int = 0
    used: set[str] = field(default_factory=set)  # cache keys this replay read or wrote
    stopped: str | None = None  # why it stopped asking the model (out of capacity)


async def replay_head(ids: list[str], cache_mode: str, out: Path) -> Replayed:
    cases = harness.load_cases()
    unknown = [i for i in ids if i not in cases]
    if unknown:
        raise SmokeError(f"not golden cases: {', '.join(unknown)}")
    cache = harness.ResponseCache(harness.LLM_CACHE, cache_mode)
    result = Replayed(out)
    for case_id in ids:
        if not harness.snapshot_path(case_id).exists():
            result.missing[case_id] = "no snapshot recorded"
            continue
        if result.stopped:
            result.missing[case_id] = f"not tried: {result.stopped}"
            continue
        try:
            record = await harness.replay(cases[case_id], cache=cache)
        except harness.CacheMisses:
            result.missing[case_id] = (
                "the cache has no answer for some of its model calls"
            )
            continue
        except harness.NotEnoughCapacity as e:
            # Keep what was replayed; the rest waits for capacity (exit 75)
            result.stopped = str(e)
            result.missing[case_id] = f"not tried: {e}"
            continue
        path = harness.write_run(record, out)
        record["_path"] = str(path)
        result.records.append(record)
    result.live, result.hits = cache.stats.live, cache.stats.hits
    result.used = set(cache.used)
    return result


def uncommitted(used: set[str]) -> list[Path]:
    """Cache entries this replay needs that git does not track: a CI run would lack them."""
    paths = [harness.LLM_CACHE / k[:2] / f"{k}.json" for k in sorted(used)]
    try:
        tracked = set(
            subprocess.run(
                ["git", "ls-files", "--", str(harness.LLM_CACHE)],
                capture_output=True,
                text=True,
                check=True,
                cwd=REPO_DIR,
            ).stdout.split()
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    return [p for p in paths if str(p.relative_to(REPO_DIR)) not in tracked]


# ─── Base: the base commit, from this checkout's cache ────────────────────────


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True, cwd=REPO_DIR
        ).stdout.strip()
    except subprocess.CalledProcessError as e:
        raise SmokeError(f"git {' '.join(args)}: {e.stderr.strip()}") from e


@contextlib.contextmanager
def base_checkout(ref: str) -> Iterator[Path]:
    """
    The commit ref names, checked out in a temporary git worktree (the
    repository root), removed afterwards even when the caller fails.
    """
    sha = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    tmp = Path(tempfile.mkdtemp(prefix="vendoriq-eval-base-"))
    tree = tmp / "tree"
    try:
        _git("worktree", "add", "--detach", "--quiet", str(tree), sha)
        yield tree
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tree)],
            capture_output=True,
            cwd=REPO_DIR,
            check=False,  # best effort: the temp folder is removed either way
        )
        shutil.rmtree(tmp, ignore_errors=True)
        # Forget the worktree even if removing it failed: git keeps no stale entry
        subprocess.run(
            ["git", "worktree", "prune"], capture_output=True, cwd=REPO_DIR, check=False
        )


def replay_base(ref: str, ids: list[str], out: Path) -> Replayed:
    """
    The cases replayed by the base commit's own code, snapshots and labels,
    with every model answer from this checkout's cache (it may hold the
    base's answers and the head's; only exact requests match).
    """
    with base_checkout(ref) as tree:
        base_backend = tree / "backend"
        base_cache = base_backend / "tests" / "eval" / "llm_cache"
        for entry in harness.LLM_CACHE.glob("*/*.json"):
            dest = base_cache / entry.parent.name / entry.name
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(entry, dest)
        base_cases = json.loads(
            (base_backend / "tests" / "eval" / "golden_dataset.json").read_text(
                encoding="utf-8"
            )
        )["cases"]
        known = {c["id"] for c in base_cases}
        result = Replayed(out)
        runnable = []
        for case_id in ids:
            if case_id not in known:
                result.missing[case_id] = "not a golden case at the base"
            elif not (
                base_backend / "tests" / "eval" / "snapshots" / f"{case_id}.json"
            ).exists():
                result.missing[case_id] = "no snapshot at the base"
            else:
                runnable.append(case_id)
        if runnable:
            env = {**PLACEHOLDER_ENV, **os.environ, "PYTHONPATH": "."}
            env.pop("VIRTUAL_ENV", None)  # the base's own environment, from its uv.lock
            proc = subprocess.run(
                [
                    "uv",
                    "run",
                    "--locked",
                    "--quiet",
                    "python",
                    "tests/eval/harness.py",
                    "replay",
                    *runnable,
                    "--cache",
                    "only",
                    "--out",
                    str(out),
                ],
                capture_output=True,
                text=True,
                cwd=base_backend,
                env=env,
                check=False,  # the exit code is read just below
            )
            if proc.returncode not in (0, 1):  # 1: some cases missed the cache
                tail = "\n".join(proc.stderr.strip().splitlines()[-5:])
                raise SmokeError(
                    f"the base replay failed (exit {proc.returncode}):\n{tail}"
                )
            for case_id in runnable:
                path = out / f"{case_id}.json"
                if path.exists():
                    record = json.loads(path.read_text(encoding="utf-8"))
                    record["_path"] = str(path)
                    result.records.append(record)
                else:
                    result.missing[case_id] = (
                        "the cache has no answer for some of the base's model calls"
                    )
        return result


# ─── The report ───────────────────────────────────────────────────────────────


@dataclass
class Outcome:
    text: str
    failures: list[str]
    report: dict  # every case the head replayed
    base: dict | None  # the cases both replayed, by the base


def compare(
    ids: list[str], head: Replayed, base: Replayed | None, *, strict: bool
) -> Outcome:
    """
    The verdict on head, against base if given.

    The absolute gates (no false APPROVE, OFAC recall 100%) are checked on
    every case the head replayed, so a case the base cannot replay never
    hides a failure. The comparison with the base (accuracy, faithfulness)
    and the table are over the cases both replayed: like with like.

    strict (the PR gate): a smoke case the head could not replay from the
    cache is a failure. Otherwise (the nightly run) it is reported.
    """
    if not head.records:
        raise SmokeError(
            "no case could be replayed from the cache: "
            + "; ".join(f"{k}: {v}" for k, v in sorted(head.missing.items()))
            + ". Run `make eval-smoke` (it asks the model for what is missing) "
            "and commit the new files in backend/tests/eval/llm_cache/"
        )
    labels = metrics.load_labels()
    full = metrics.compute(head.records, labels)
    failures, unmeasured = metrics.gates(full)
    if strict and head.missing:
        failures.insert(
            0,
            f"{len(head.missing)} smoke case(s) could not be replayed from the "
            "committed cache: run `make eval-smoke` (it asks the model for what "
            "is missing) and commit the new files in backend/tests/eval/llm_cache/",
        )
    partial = {
        r["case_id"]: r["result"]["unavailable_agents"]
        for r in head.records
        if (r.get("result") or {}).get("unavailable_agents")
    }
    if strict and partial:
        # A decision made without some of the five analyses is not the
        # pipeline's answer, so its metrics would mislead (usually the model's
        # limit ran out mid-case with --cache use).
        failures.append(
            f"{len(partial)} smoke case(s) decided without every analysis: "
            + "; ".join(
                f"{k} ({', '.join(v)} did not answer)"
                for k, v in sorted(partial.items())
            )
            + ". Run `make eval-smoke` again once the model's limit resets"
        )
    table, against = full, None
    head_ids = [r["case_id"] for r in head.records]
    if base is not None:
        base_ids = {r["case_id"] for r in base.records}
        common = [c for c in dict.fromkeys(head_ids) if c in base_ids]
        if common:
            table = metrics.compute(
                [r for r in head.records if r["case_id"] in base_ids], labels
            )
            against = metrics.compute(
                [r for r in base.records if r["case_id"] in common], labels
            )
            absolute = set(metrics.gates(table)[0])
            failures += [  # only what comparing with the base adds
                f for f in metrics.gates(table, against)[0] if f not in absolute
            ]
        else:
            unmeasured.append(
                "change against the base: the base could replay none of these cases"
            )
    n_head = len(set(head_ids))
    lines = [
        MARKER,
        "## Eval smoke set" if strict else "## Eval: every recorded case",
        "",
        (
            f"{n_head} of {len(ids)} cases replayed; model calls: {head.live} live, "
            f"{head.hits} from the cache."
        ),
    ]
    if against is not None and table["cases"] < n_head:
        lines.append(
            f"The table compares the {table['cases']} cases the base replayed too; "
            f"the gates cover all {n_head}."
        )
    lines.append("")
    skipped = dict(head.missing)
    for case, why in (base.missing if base else {}).items():
        # A case both sides missed keeps both reasons: the head's is the one to act on
        skipped[case] = (
            f"{skipped[case]}; base: {why}" if case in skipped else f"base: {why}"
        )
    if skipped:
        lines += [
            "Not compared:",
            "",
            *[f"- `{case}`: {why}" for case, why in sorted(skipped.items())],
            "",
        ]
    if partial:
        lines += [
            "Decided without every analysis:",
            "",
            *[
                f"- `{case}`: {', '.join(agents)} did not answer"
                for case, agents in sorted(partial.items())
            ],
            "",
        ]
    lines.append(
        metrics.render(table, against, verdict=(failures, unmeasured)).rstrip("\n")
    )
    return Outcome("\n".join(lines) + "\n", failures, full, against)


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = parser.add_mutually_exclusive_group()
    which.add_argument(
        "--cases", nargs="+", help="these cases instead of the smoke set"
    )
    which.add_argument(
        "--all-recorded",
        action="store_true",
        help="every golden case with a snapshot; cases the cache cannot answer are reported, not failed",
    )
    parser.add_argument("--base", help="git ref to compare with, e.g. origin/main")
    parser.add_argument("--cache", choices=("use", "only"), default="only")
    parser.add_argument(
        "--out", type=Path, help="run folders go here (default: a temporary folder)"
    )
    parser.add_argument(
        "--report", type=Path, help="also write the Markdown report here"
    )
    parser.add_argument("--json", type=Path, help="also write the metrics here")
    args = parser.parse_args(argv)

    out = args.out or Path(tempfile.mkdtemp(prefix="vendoriq-eval-"))
    try:
        if args.all_recorded:
            ids = recorded(harness.load_cases())
        else:
            ids = args.cases or load_smoke()
        head = asyncio.run(replay_head(ids, args.cache, out / "head"))
        base = replay_base(args.base, ids, out / "base") if args.base else None
        if head.stopped and not head.records:
            raise harness.NotEnoughCapacity(head.stopped, 0)
        outcome = compare(ids, head, base, strict=not args.all_recorded)
    except harness.NotEnoughCapacity as e:
        print(f"stopped: {e}", file=sys.stderr)
        return EXIT_RETRY_LATER
    except (
        SmokeError,
        harness.HarnessError,
        harness.SnapshotError,
        metrics.MetricsError,
    ) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    print(outcome.text, end="")
    if args.report:
        args.report.write_text(outcome.text, encoding="utf-8")
    if args.json:
        args.json.write_text(
            json.dumps(
                {
                    "cases": ids,
                    "head": outcome.report,
                    "base": outcome.base,
                    "failures": outcome.failures,
                    "missing": head.missing,
                },
                indent=2,
                sort_keys=True,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
    if args.cache == "use":
        new = uncommitted(head.used)
        if new:
            print(
                f"\n{len(new)} cache entr{'y' if len(new) == 1 else 'ies'} these cases need "
                "are not committed. CI replays only committed answers, so commit them:\n"
                + "  git add \\\n"
                + " \\\n".join(f"    {p.relative_to(REPO_DIR)}" for p in new),
                file=sys.stderr,
            )
    print(f"runs: {out}", file=sys.stderr)
    if head.stopped:
        print(
            f"stopped asking the model: {head.stopped}\n"
            "run it again later for the cases not tried (exit 75)",
            file=sys.stderr,
        )
        if not args.all_recorded:
            # The smoke set is incomplete: its verdict is not one yet
            return EXIT_RETRY_LATER
    return EXIT_GATE if outcome.failures else 0


if __name__ == "__main__":
    sys.exit(main())
