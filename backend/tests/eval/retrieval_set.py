"""
The retrieval test set (ADR 0037): labelled queries over the shared
knowledge base, and tenant queries over past evaluations.

    make eval-retrieval-set   # every query through the production retrieval

tests/eval/retrieval_set.json labels industries, not query strings: the
production retrieval (knowledge_base.retrieve) builds the query from the
industry and the agent, so each industry is asked once per agent for the
benchmarks and once per agent that gets compliance requirements. Each
answer is labelled with the chunk ids that should come back ([] when no
benchmark covers the industry).

The tenant queries run on a store holding past evaluations of three
organisations, written in the production format. A query may return only
its own org's evaluations, and only the ones its label allows (never the
vendor's own).

Writes tests/eval/runs/<UTC time>/retrieval_set.json: every query with
its ranking, distances, the chunks that reached the prompt and its label,
then a summary. Exit 1 when a tenant query returns another org's
evaluation or one its label does not allow; the quality numbers are a
baseline, not a gate (Phase 2b item 8 sets the gate). Exit 2 when the set
itself is malformed. No model, no key, no database; the eval store is a
throwaway folder.
"""

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import knowledge_base as kb

SET = EVAL_DIR / "retrieval_set.json"
RUNS = EVAL_DIR / "runs"
# The agents, in pipeline order (tests check this matches pipeline.AGENTS;
# importing the pipeline here would load every agent)
AGENTS = ("financial", "compliance", "operational", "reputation", "strategic")
KINDS = ("canonical", "variant", "trap", "none")
MIN_INDUSTRIES = 40
# The vendor name in shared queries: the benchmarks and requirements do not
# depend on it, and no past evaluation exists in the shared store
VENDOR = "Vendor under test"
# The org of the shared queries: it has no past evaluations in their store
SHARED_ORG = "c0000000-0000-4000-8000-0000000000e0"


class SetError(Exception):
    """The test set itself is wrong: said so the labeller can fix it."""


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


# ─── The set ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Entry:
    industry: str | None
    group: str
    kind: str
    benchmark: tuple[str, ...]  # the benchmark ids that should come back
    compliance: tuple[str, ...]  # the compliance ids that should come back


@dataclass(frozen=True)
class TenantQuery:
    id: str
    org: str  # canonical uuid
    vendor_name: str
    industry: str
    domain: str
    allowed: tuple[str, ...]  # evaluation ids that may reach the prompt


@dataclass(frozen=True)
class RetrievalSet:
    entries: tuple[Entry, ...]
    evaluations: tuple[dict, ...]  # {"id", "org" (uuid), "result"}
    queries: tuple[TenantQuery, ...]


def load(path: Path = SET) -> RetrievalSet:
    """The set, checked: a mistake in it raises SetError naming the entry."""
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SetError(f"{path}: {e}") from e
    if body.get("version") != 1:
        raise SetError(f"{path}: version {body.get('version')!r}, expected 1")
    try:
        return RetrievalSet(_entries(body["groups"]), *_tenancy(body["tenancy"]))
    except (KeyError, TypeError) as e:
        raise SetError(f"{path}: missing or malformed {e}") from e


def _entries(groups: list[dict]) -> tuple[Entry, ...]:
    bench_ids = {d["id"] for d in kb.BENCHMARK_DOCS}
    comp_ids = {d["id"] for d in kb.COMPLIANCE_DOCS}
    entries: list[Entry] = []
    seen: dict[str, str] = {}
    for g in groups:
        name = g["group"]
        bench, comp = tuple(g["benchmark"]), tuple(g["compliance"])
        if not set(bench) <= bench_ids or len(bench) > 1:
            raise SetError(
                f"group {name}: benchmark {list(bench)} is not one known id or none"
            )
        if not set(comp) <= comp_ids or "comp_universal" not in comp:
            raise SetError(
                f"group {name}: compliance {list(comp)} must be known ids with comp_universal"
            )
        if not g.get("why"):
            raise SetError(f"group {name}: no 'why'")
        for item in g["industries"]:
            industry, kind = item["industry"], item["kind"]
            if kind not in KINDS:
                raise SetError(f"{industry!r}: kind {kind!r} is not one of {KINDS}")
            if (kind == "none") != (not bench):
                raise SetError(
                    f"{industry!r}: kind 'none' means no benchmark, and only that"
                )
            key = str(industry).casefold().strip()
            if key in seen:
                raise SetError(f"{industry!r} is in groups {seen[key]} and {name}")
            seen[key] = name
            entries.append(Entry(industry, name, kind, bench, comp))
    if len(entries) < MIN_INDUSTRIES:
        raise SetError(
            f"{len(entries)} industries; the set needs at least {MIN_INDUSTRIES}"
        )
    covered = {d["id"] for d in kb.BENCHMARK_DOCS} - {
        b for e in entries for b in e.benchmark
    }
    if covered:
        raise SetError(f"no industry is labelled with {sorted(covered)}")
    return tuple(entries)


def _tenancy(t: dict) -> tuple[tuple[dict, ...], tuple[TenantQuery, ...]]:
    try:
        orgs = {name: kb.require_org(uuid) for name, uuid in t["orgs"].items()}
    except kb.MissingOrgError as e:
        raise SetError(f"tenancy.orgs: {e}") from e
    evaluations, owner = [], {}
    for e in t["evaluations"]:
        if e["id"] in owner:
            raise SetError(f"evaluation {e['id']} is listed twice")
        if e["org"] not in orgs:
            raise SetError(f"evaluation {e['id']}: unknown org {e['org']!r}")
        owner[e["id"]] = (e["org"], e["vendor_name"])
        result = {k: v for k, v in e.items() if k not in ("id", "org")}
        evaluations.append({"id": e["id"], "org": orgs[e["org"]], "result": result})
    queries, ids = [], set()
    for q in t["queries"]:
        if q["id"] in ids:
            raise SetError(f"tenant query {q['id']} is listed twice")
        ids.add(q["id"])
        if q["org"] not in orgs or q["domain"] not in AGENTS:
            raise SetError(
                f"{q['id']}: unknown org {q['org']!r} or agent {q['domain']!r}"
            )
        vendor = q["vendor_name"].casefold().strip()
        for allowed in q["allowed"]:
            org, of = owner.get(allowed, (None, None))
            if org != q["org"] or str(of).casefold().strip() == vendor:
                raise SetError(
                    f"{q['id']}: {allowed} may not be allowed: it is not {q['org']}'s, "
                    "or it is the vendor's own"
                )
        if not q.get("why"):
            raise SetError(f"{q['id']}: no 'why'")
        queries.append(
            TenantQuery(
                q["id"],
                orgs[q["org"]],
                q["vendor_name"],
                q["industry"],
                q["domain"],
                tuple(sorted(q["allowed"])),
            )
        )
    return tuple(evaluations), tuple(queries)


def shared_query_count(entries: tuple[Entry, ...]) -> dict[str, int]:
    per_entry = {kb.BENCHMARKS: len(AGENTS), kb.COMPLIANCE: len(kb.COMPLIANCE_DOMAINS)}
    return {coll: n * len(entries) for coll, n in per_entry.items()}


# ─── Running it ───────────────────────────────────────────────────────────────


def _row(query: kb.Query, relevant: tuple[str, ...], **about: Any) -> dict:
    return {
        **about,
        "collection": query.collection,
        "query": query.text,
        "relevant": list(relevant),
        "ranked": [h.id for h in query.hits],
        "distances": [h.distance for h in query.hits],
        "used": query.used,
        "error": query.error,
    }


async def run_shared(
    entries: tuple[Entry, ...], store: kb.Collections, org: str
) -> list[dict]:
    """Every industry, once per agent; org must have no past evaluations in store."""
    rows = []
    for e in entries:
        for domain in AGENTS:
            got = await kb.retrieve(store, VENDOR, e.industry, domain, org, rank=None)
            labels = {kb.BENCHMARKS: e.benchmark, kb.COMPLIANCE: e.compliance}
            for q in got.queries:
                if q.collection in labels:
                    rows.append(
                        _row(
                            q,
                            labels[q.collection],
                            industry=e.industry,
                            group=e.group,
                            kind=e.kind,
                            agent=domain,
                        )
                    )
    return rows


async def store_evaluations(
    store: kb.Collections, evaluations: tuple[dict, ...]
) -> None:
    for e in evaluations:
        document, metadata = kb.evaluation_entry(e["result"], e["org"])
        await store.evaluations.upsert(
            ids=[e["id"]], documents=[document], metadatas=[metadata]
        )


async def run_tenancy(rs: RetrievalSet, store: kb.Collections) -> list[dict]:
    """The tenant queries; store must hold rs.evaluations and nothing else."""
    org_of = {e["id"]: e["org"] for e in rs.evaluations}
    rows = []
    for t in rs.queries:
        got = await kb.retrieve(store, t.vendor_name, t.industry, t.domain, t.org)
        [q] = [q for q in got.queries if q.collection == kb.PAST_EVALUATIONS]
        returned = [h.id for h in q.hits]
        row = _row(
            q, t.allowed, id=t.id, org=t.org, vendor_name=t.vendor_name, agent=t.domain
        )
        row["other_org"] = sorted(i for i in returned if org_of.get(i) != t.org)
        row["not_allowed"] = sorted(set(q.used) - set(t.allowed))
        row["ok"] = not row["other_org"] and not row["not_allowed"] and not q.error
        rows.append(row)
    return rows


def summary(shared: list[dict], tenancy: list[dict]) -> dict:
    """
    What the prompt got, against the labels. Item 3 scores the full
    rankings (precision, recall, hit@k, MRR); these are the plain counts.
    """

    def tally(rows: list[dict]) -> dict:
        labelled = [r for r in rows if r["relevant"]]
        unlabelled = [r for r in rows if not r["relevant"]]
        return {
            "queries": len(rows),
            # A labelled query whose prompt got only right chunks, at least one
            "prompt_right": sum(
                bool(r["used"]) and set(r["used"]) <= set(r["relevant"])
                for r in labelled
            ),
            "labelled": len(labelled),
            # The share of the right chunks that reached the prompt, averaged
            "prompt_recall": round(
                sum(
                    len(set(r["used"]) & set(r["relevant"])) / len(r["relevant"])
                    for r in labelled
                )
                / len(labelled),
                4,
            )
            if labelled
            else None,
            # Nothing should come back, and something did
            "no_label_but_used": sum(bool(r["used"]) for r in unlabelled),
            "unlabelled": len(unlabelled),
        }

    out: dict[str, Any] = {}
    for coll in (kb.BENCHMARKS, kb.COMPLIANCE):
        rows = [r for r in shared if r["collection"] == coll]
        by_group: dict[str, list[dict]] = defaultdict(list)
        by_kind: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            by_group[r["group"]].append(r)
            by_kind[r["kind"]].append(r)
        out[coll] = {
            "all": tally(rows),
            "by_group": {g: tally(rs) for g, rs in sorted(by_group.items())},
            "by_kind": {k: tally(rs) for k, rs in sorted(by_kind.items())},
        }
    out["tenancy"] = {
        "queries": len(tenancy),
        "ok": sum(r["ok"] for r in tenancy),
        "other_org_returned": [r["id"] for r in tenancy if r["other_org"]],
        "not_allowed_used": [r["id"] for r in tenancy if r["not_allowed"]],
        "errors": [r["id"] for r in tenancy if r["error"]],
    }
    out["errors"] = [
        f"{r['industry']} {r['agent']} {r['collection']}" for r in shared if r["error"]
    ]
    return out


def run(rs: RetrievalSet) -> dict:
    """The whole set, each part on a fresh eval store."""
    retrieval = _sibling("retrieval")

    async def tenancy_part(store: kb.Collections) -> list[dict]:
        await store_evaluations(store, rs.evaluations)
        return await run_tenancy(rs, store)

    with retrieval.eval_store() as store:
        shared = retrieval.blocking(
            run_shared(rs.entries, store, kb.require_org(SHARED_ORG))
        )
    with retrieval.eval_store() as store:
        tenancy = retrieval.blocking(tenancy_part(store))
    return {
        "set": {
            "industries": len(rs.entries),
            "shared_queries": shared_query_count(rs.entries),
            "tenant_queries": len(rs.queries),
        },
        "summary": summary(shared, tenancy),
        "shared": shared,
        "tenancy": tenancy,
    }


def failed(body: dict) -> bool:
    t = body["summary"]["tenancy"]
    return bool(
        t["other_org_returned"]
        or t["not_allowed_used"]
        or t["errors"]
        or body["summary"]["errors"]
    )


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "-"


def render(body: dict) -> str:
    s, n = body["summary"], body["set"]
    lines = [
        "## Retrieval test set",
        "",
        (
            f"{n['industries']} industries: {n['shared_queries'][kb.BENCHMARKS]} benchmark and "
            f"{n['shared_queries'][kb.COMPLIANCE]} compliance queries; "
            f"{n['tenant_queries']} tenant queries."
        ),
        "",
        "Only the nearest chunk of each collection reaches the prompt.",
        "",
        "| Group | Benchmark right | Wrong benchmark where none applies | Compliance rules reached |",
        "| --- | --- | --- | --- |",
    ]
    bench, comp = s[kb.BENCHMARKS], s[kb.COMPLIANCE]
    for group in [*bench["by_group"], "all"]:
        b = bench["all"] if group == "all" else bench["by_group"][group]
        c = comp["all"] if group == "all" else comp["by_group"][group]
        recall = (
            "-" if c["prompt_recall"] is None else f"{100 * c['prompt_recall']:.0f}%"
        )
        lines.append(
            f"| {'**all**' if group == 'all' else group} | {_pct(b['prompt_right'], b['labelled'])} "
            f"| {_pct(b['no_label_but_used'], b['unlabelled'])} | {recall} |"
        )
    lines += ["", "| Kind of name | Benchmark right |", "| --- | --- |"]
    for kind, b in bench["by_kind"].items():
        if b["labelled"]:
            lines.append(f"| {kind} | {_pct(b['prompt_right'], b['labelled'])} |")
    t = s["tenancy"]
    lines += [
        "",
        f"Tenancy: {t['ok']} of {t['queries']} queries return only what they may.",
    ]
    for label, ids in (
        ("another org's evaluation returned", t["other_org_returned"]),
        ("an evaluation not allowed reached the prompt", t["not_allowed_used"]),
        ("query failed", t["errors"]),
    ):
        if ids:
            lines.append(f"- FAIL, {label}: {', '.join(ids)}")
    for line in s["errors"]:
        lines.append(f"- FAIL, query failed: {line}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--set", type=Path, default=SET, help="the labelled set")
    parser.add_argument(
        "--out", type=Path, help="run folder (default: tests/eval/runs/<time>)"
    )
    args = parser.parse_args(argv)
    try:
        rs = load(args.set)
    except SetError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    body = run(rs)
    out = args.out or RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "retrieval_set.json"
    path.write_text(
        json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    report = render(body)
    (out / "retrieval_set.md").write_text(report, encoding="utf-8")
    print(report + f"\n-> {path}")
    return 1 if failed(body) else 0


if __name__ == "__main__":
    sys.exit(main())
