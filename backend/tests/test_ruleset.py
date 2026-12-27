"""The committed branch ruleset must require exactly the jobs CI defines.

A required check that no CI job reports blocks every PR; a CI job missing
from the ruleset can fail without blocking the merge, so a job left out of
the ruleset must be listed in NOT_REQUIRED on purpose.
"""

import json
import pathlib
import re

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
CI = REPO / ".github" / "workflows" / "ci.yml"
RULESET = REPO / ".github" / "rulesets" / "main.json"

# CI jobs that run on every PR but are not (yet) required checks
NOT_REQUIRED = {"docker images build"}


def _ci_job_names() -> set[str]:
    # Job display names are the only 4-space-indented `name:` keys in ci.yml
    text = CI.read_text(encoding="utf-8")
    return set(re.findall(r"^    name: (.+?)\s*$", text, flags=re.MULTILINE))


def _ruleset() -> dict:
    return json.loads(RULESET.read_text(encoding="utf-8"))


def _rule(kind: str) -> dict:
    return next(r for r in _ruleset()["rules"] if r["type"] == kind)


def test_required_checks_match_ci_jobs():
    required = {
        c["context"]
        for c in _rule("required_status_checks")["parameters"]["required_status_checks"]
    }
    jobs = _ci_job_names()
    assert NOT_REQUIRED <= jobs
    assert required == jobs - NOT_REQUIRED
    assert len(required) == 5


def test_main_requires_prs_linear_history_and_no_bypass():
    ruleset = _ruleset()
    assert ruleset["enforcement"] == "active"
    assert ruleset["conditions"]["ref_name"]["include"] == ["~DEFAULT_BRANCH"]
    assert ruleset["bypass_actors"] == []
    kinds = {r["type"] for r in ruleset["rules"]}
    assert {
        "pull_request",
        "required_linear_history",
        "non_fast_forward",
        "deletion",
    } <= kinds
    assert "merge" not in _rule("pull_request")["parameters"]["allowed_merge_methods"]


def test_a_pr_need_not_be_rebased_before_it_merges():
    # ADR 0031: requiring "up to date with main" made every merge put every
    # other PR behind, so Dependabot's could not auto-merge. CI's push to
    # main re-checks the merged result.
    assert not _rule("required_status_checks")["parameters"][
        "strict_required_status_checks_policy"
    ]
    on = yaml.safe_load(CI.read_text(encoding="utf-8"))[True]  # YAML reads "on" as True
    assert on["push"]["branches"] == ["main"]


AUTOMERGE = REPO / ".github" / "workflows" / "dependabot-automerge.yml"


def test_only_dependabots_minor_and_patch_updates_are_auto_merged():
    flow = yaml.safe_load(AUTOMERGE.read_text(encoding="utf-8"))
    [job] = flow["jobs"].values()
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in job["if"]
    meta, enable = job["steps"]
    assert meta["uses"].startswith("dependabot/fetch-metadata@")
    condition = enable["if"]
    assert "semver-major" not in condition
    assert set(re.findall(r"version-update:semver-\w+", condition)) == {
        "version-update:semver-minor",
        "version-update:semver-patch",
    }
    # Auto-merge only: the ruleset's required checks still gate the merge
    assert enable["run"].startswith("gh pr merge --auto --squash")
    assert flow["permissions"] == {"contents": "write", "pull-requests": "write"}
