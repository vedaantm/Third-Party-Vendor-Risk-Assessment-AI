# ADR 0031: Auto-merge Dependabot's minor and patch updates

- **Status:** accepted
- **Date:** 2026-12-27
- **Supersedes in part:** ADR 0003 (the "up to date with `main`" rule)

## Context

ADR 0003 required every PR to be up to date with `main` before it merges.
With several Dependabot PRs open, each merge put all the others behind:
every one then needed `@dependabot rebase`, a fresh CI run and a manual
merge, one after another. Dependabot rebases on its own only when a PR
conflicts, not when it is merely behind. Seven PRs were open on
2026-12-27, and the owner asked for this to stop needing them.

## Decision

1. **A workflow turns on auto-merge for Dependabot's minor and patch
   updates** (`.github/workflows/dependabot-automerge.yml`). It reads the
   update type with `dependabot/fetch-metadata`. For a grouped PR, that
   is the largest update in the group. Only PRs opened by `dependabot[bot]`
   in this repository qualify.
2. **Major updates are not auto-merged.** They can change behaviour the
   tests do not cover (Tailwind 3 to 4 changed the config format;
   TypeScript 7 is a new compiler), so a person reads and merges them.
3. **The ruleset no longer requires a PR to be up to date with `main`**
   (`strict_required_status_checks_policy: false`). Every other rule
   stands: a PR, the five required checks green on the PR's own commit,
   resolved threads, linear history, no bypass.
4. **Auto-merge does not bypass anything.** It merges when the ruleset
   would allow a manual merge, so a red check blocks it.

## Consequences

- Dependabot's minor and patch PRs merge without anyone touching them.
- Two PRs can each pass on their own and still break `main` together.
  CI runs on every push to `main`, so that shows up as a red run on `main`
  right after the merge, and a revert PR fixes it. This applies to every
  PR, not only Dependabot's.
- Repository settings this relies on: **Allow auto-merge** and
  **Automatically delete head branches**. These are set in the repo's
  settings, not in a file.
