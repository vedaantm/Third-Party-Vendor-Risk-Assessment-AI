"""
The verdict on a promptfoo run of the per-prompt regression tests (ADR 0035).

promptfoo exits 0 when a test errors (a missing cached answer, a provider
that failed to load), so its exit code can't be the gate. This reads its
JSON output and decides:

  0   every test passed
  1   a check failed, a test errored, or the run holds fewer tests than
      promptfooconfig.yaml defines
  2   usage: the results file is missing or unreadable
  75  nothing failed, but the model's limit stopped some tests (retry later)

It prints a Markdown report (the PR comment and job summary) and, with
--list-uncommitted, the cache files the run used that git does not track:
a CI run would lack them.

    python tests/promptfoo/report.py RESULTS.json [--report OUT.md] [--list-uncommitted]
"""

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
LLM_CACHE = HERE / "llm_cache"
REPO_DIR = HERE.parents[2]
MARKER = "<!-- vendoriq-prompt-tests -->"

NOT_TRIED = "not tried: "


@dataclass
class Row:
    test: str
    status: str  # pass | fail | error | not tried
    detail: str = ""


@dataclass
class Verdict:
    rows: list[Row] = field(default_factory=list)
    expected: int = 0
    used: set[str] = field(default_factory=set)
    live: int = 0
    hits: int = 0

    def count(self, status: str) -> int:
        return sum(r.status == status for r in self.rows)

    @property
    def code(self) -> int:
        if self.count("fail") or self.count("error") or len(self.rows) < self.expected:
            return 1
        return 75 if self.count("not tried") else 0


def _failed_checks(result: dict) -> str:
    grading = result.get("gradingResult") or {}
    parts = [
        c.get("reason") or "failed"
        for c in grading.get("componentResults") or []
        if not c.get("pass")
    ]
    return "; ".join(parts) or grading.get("reason") or "failed"


def read(results_path: Path) -> Verdict:
    data = json.loads(results_path.read_text(encoding="utf-8"))
    # The tests promptfoo loaded from promptfooconfig.yaml: every one must have run
    verdict = Verdict(expected=len(data["config"]["tests"]))
    for result in data["results"]["results"]:
        test = (result.get("testCase") or {}).get("description") or "(no description)"
        meta = (result.get("response") or {}).get("metadata") or {}
        verdict.used.update(meta.get("cache_keys") or [])
        stats = meta.get("cache") or {}
        verdict.live += stats.get("live", 0)
        verdict.hits += stats.get("hits", 0)
        error = result.get("error") or (result.get("response") or {}).get("error")
        if error:
            status = "not tried" if str(error).startswith(NOT_TRIED) else "error"
            verdict.rows.append(Row(test, status, str(error)))
        elif result.get("success"):
            verdict.rows.append(Row(test, "pass"))
        else:
            verdict.rows.append(Row(test, "fail", _failed_checks(result)))
    return verdict


def render(verdict: Verdict) -> str:
    passed = verdict.count("pass")
    lines = [
        MARKER,
        "## Prompt regression tests",
        "",
        (
            f"{passed} of {verdict.expected} tests pass; model calls: "
            f"{verdict.live} live, {verdict.hits} from the cache."
        ),
        "",
    ]
    if len(verdict.rows) < verdict.expected:
        lines += [
            (
                f"- **FAIL** only {len(verdict.rows)} of the {verdict.expected} tests "
                "in promptfooconfig.yaml ran"
            ),
            "",
        ]
    problems = [r for r in verdict.rows if r.status != "pass"]
    if problems:
        lines += ["| Test | Result | Why |", "|---|---|---|"]
        for r in problems:
            why = r.detail.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {r.test} | **{r.status.upper()}** | {why} |")
        lines.append("")
    elif len(verdict.rows) == verdict.expected:
        lines += ["- All tests pass.", ""]
    return "\n".join(lines)


def uncommitted(used: set[str]) -> list[Path]:
    paths = [LLM_CACHE / k[:2] / f"{k}.json" for k in sorted(used)]
    tracked = set(
        subprocess.run(
            ["git", "ls-files", "--", str(LLM_CACHE)],
            capture_output=True,
            text=True,
            check=True,
            cwd=REPO_DIR,
        ).stdout.split()
    )
    return [p for p in paths if str(p.relative_to(REPO_DIR)) not in tracked]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("results", type=Path, help="promptfoo's JSON output (-o)")
    parser.add_argument(
        "--report", type=Path, help="also write the Markdown report here"
    )
    parser.add_argument(
        "--list-uncommitted",
        action="store_true",
        help="print the cache files the run used that git does not track",
    )
    args = parser.parse_args(argv)
    try:
        verdict = read(args.results)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"cannot read {args.results}: {e}", file=sys.stderr)
        return 2
    text = render(verdict)
    print(text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8")
    if args.list_uncommitted:
        missing = uncommitted(verdict.used)
        if missing:
            print("New answers in the cache; commit them with:\n\n  git add \\")
            print(" \\\n".join(f"    {p.relative_to(REPO_DIR)}" for p in missing))
    return verdict.code


if __name__ == "__main__":
    sys.exit(main())
