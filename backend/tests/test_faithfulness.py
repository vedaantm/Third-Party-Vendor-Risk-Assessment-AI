"""
The faithfulness judge (tests/eval/faithfulness.py, ADR 0033). The model
is faked; nothing here reaches the network.
"""

import asyncio
import csv
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
import vendors

from app.orchestrator import pipeline
from app.orchestrator.sources import RecordingSource, Snapshot

EVAL = Path(__file__).parent / "eval"


def _load(name: str):
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(f"eval_{name}", EVAL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


faith = _load("faithfulness")
harness = _load("harness")

V = faith.Verdict
PROFILE = {
    "company_name": "Buyer",
    "industry": "Financial Services",
    "contract_value": 1.0,
    "contract_years": 1,
    "risk_appetite": "medium",
    "priorities": ["security"],
    "dealbreakers": ["active OFAC sanctions"],
    "nice_to_have": [],
}
CASE = {
    "id": "case-x",
    "vendor_name": "Okta",
    "vendor_identity": vendors.OKTA.as_dict(),
    "client_profile": PROFILE,
    "expected_recommendation": "REVIEW",
}


def run(coro):
    return asyncio.run(coro)


# ── Statements ────────────────────────────────────────────────────────────────


def test_sentences_split_at_full_stops_not_at_abbreviations_numbers_or_brackets():
    text = (
        "Okta clears the U.S. sanctions screen [OFAC list v. 2]. Its current ratio is 2.48, "
        "e.g. above 1.8 [Yahoo Finance]. Okta, Inc. reports 12.5% growth! "
        "Is that enough? (It cites trust.okta.com. Then more.) Yes.\n"
        "- A bullet point here\n**Verdict:** Approve with conditions."
    )
    assert faith.split_sentences(text) == [
        "Okta clears the U.S. sanctions screen [OFAC list v. 2].",
        "Its current ratio is 2.48, e.g. above 1.8 [Yahoo Finance].",
        "Okta, Inc. reports 12.5% growth!",
        "Is that enough?",
        "(It cites trust.okta.com. Then more.) Yes.",
        "A bullet point here",
        "Verdict: Approve with conditions.",
    ]


def test_headings_and_fragments_are_not_statements():
    assert faith.split_sentences("Key signals:\n\n**Liquidity**\n---\nOK.") == []


def test_statements_are_numbered_over_reasoning_explanation_and_each_red_flag():
    output = {
        "reasoning": "Revenue grew 12%. Debt is low.",
        "explanation": "Strong balance sheet overall.",
        "red_flags": ["Going concern doubt noted", "x", 7],
        "evidence": ["net_margin: 12%"],
    }
    assert faith.statements(output) == [
        {"n": 1, "field": "reasoning", "text": "Revenue grew 12%."},
        {"n": 2, "field": "reasoning", "text": "Debt is low."},
        {"n": 3, "field": "explanation", "text": "Strong balance sheet overall."},
        {"n": 4, "field": "red_flags", "text": "Going concern doubt noted"},
    ]


# ── The evidence check ────────────────────────────────────────────────────────

CONTEXT = (
    'Data provided:\n{\n  "net_margin": 18.22,\n  "certifications_found": [\n    "CSA_STAR"\n  ],\n'
    '  "rag_context": "Typical current ratio 1.8\\u20132.5.\\nNet margin healthy above 12%."\n}'
)


@pytest.mark.parametrize(
    ("evidence", "found"),
    [
        ('"net_margin": 18.22', True),
        ("net_margin: 18.22", True),  # the JSON's quote marks do not matter
        ("NET_MARGIN:   18.22", True),  # nor case and spacing
        (
            "Typical current ratio 1.8–2.5.",
            True,
        ),  # the input's –, as the model reads it
        (
            "Typical current ratio 1.8-2.5. Net margin healthy above 12%",
            True,
        ),  # over a \n
        ("net_margin ... CSA_STAR", True),
        ("net_margin … CSA_STAR", True),
        ("net margin of 18.22%", False),  # a paraphrase
        ("net_margin ... SOC2", False),  # every part must be there
        ("12%", False),  # too short to show anything
        ("", False),
        ("   ...  ", False),
    ],
)
def test_evidence_must_be_in_the_input_word_for_word(evidence, found):
    assert faith.evidence_found(evidence, CONTEXT) is found


ITEMS = [
    {"n": i, "field": "reasoning", "text": f"statement {i}"} for i in (1, 2, 3, 4, 5)
]


def test_the_code_checks_every_verdict():
    rows = faith.check(
        [
            V(
                statement=1,
                verdict="supported",
                evidence='"net_margin": 18.22',
                reason="r",
            ),
            V(
                statement=2,
                verdict="Supported ",
                evidence="net margin of 18%",
                reason="r",
            ),
            V(statement=3, verdict="contradicted", evidence="", reason="r"),
            V(
                statement=3,
                verdict="supported",
                evidence="net_margin",
                reason="second answer",
            ),
            V(statement=4, verdict="maybe", evidence="", reason="r"),
            V(
                statement=9,
                verdict="supported",
                evidence="net_margin",
                reason="no such statement",
            ),
        ],
        ITEMS,
        CONTEXT,
    )
    got = [(r["n"], r["verdict"], r["judge_said"]) for r in rows]
    assert got == [
        (1, "supported", "supported"),
        (2, "unsupported", "supported"),  # its evidence is not in the input
        (3, "unsupported", "contradicted"),  # the first answer counts; no evidence
        (4, "unjudged", "maybe"),
        (5, "unjudged", None),  # never answered: never counted as supported
    ]
    assert "evidence is not in the input" in rows[1]["check"]
    assert rows[4]["check"] == "the judge gave no verdict"


def test_the_score_is_over_judged_statements_and_faithful_means_every_one_supported():
    rows = [
        {"verdict": v} for v in ("supported", "supported", "unsupported", "unjudged")
    ]
    s = faith.summarise(rows)
    assert s["counts"] == {
        "supported": 2,
        "unsupported": 1,
        "contradicted": 0,
        "unjudged": 1,
    }
    assert s["score"] == round(2 / 3, 4)
    assert s["faithful"] is False
    assert faith.summarise([{"verdict": "supported"}])["faithful"] is True
    assert faith.summarise([{"verdict": "unjudged"}]) == {
        "counts": {"supported": 0, "unsupported": 0, "contradicted": 0, "unjudged": 1},
        "score": None,
        "faithful": False,
    }
    assert faith.summarise([])["faithful"] is False


# ── The model call: retries and limits ────────────────────────────────────────


class FakeLLM:
    def __init__(self, script, log, effort="medium"):
        self.script, self.log, self.effort = script, log, effort

    def with_structured_output(self, schema, **kw):
        assert schema is faith.Judgement and kw == {
            "method": "json_schema",
            "strict": True,
        }
        return self

    def model_copy(self, update):
        self.log.append(update)
        return FakeLLM(self.script, self.log, update["reasoning_effort"])

    async def ainvoke(self, messages):
        self.log.append(("call", self.effort, messages[1].content))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def failed(generation):
    e = Exception("400 json_validate_failed")
    e.body = {
        "error": {"code": "json_validate_failed", "failed_generation": generation}
    }
    return e


def limited(message):
    e = Exception(message)
    e.status_code = 429
    return e


@pytest.fixture
def fake_model(monkeypatch):
    from app.llm import config

    made = {}

    def install(script):
        log = []
        monkeypatch.setattr(
            config,
            "get_llm",
            lambda **kw: (
                made.update(kw) or FakeLLM(script, log, kw["reasoning_effort"])
            ),
        )
        return log, made

    return install


def test_the_judge_asks_once_with_its_prompt_and_the_numbered_statements(fake_model):
    log, made = fake_model(
        [
            faith.Judgement(
                verdicts=[V(statement=1, verdict="supported", evidence="e", reason="r")]
            )
        ]
    )
    got = run(faith.ask_model("THE DATA", [{"n": 1, "text": "Okta is fine."}]))
    assert [v.statement for v in got] == [1]
    assert made == {
        "model_id": "openai/gpt-oss-20b",
        "max_tokens": 3500,
        "reasoning_effort": "low",
    }
    assert log == [
        (
            "call",
            "low",
            "THE ANALYST'S INPUT\n<<<\nTHE DATA\n>>>\n\nSTATEMENTS\n1. Okta is fine.",
        )
    ]


def test_an_unreadable_answer_is_not_asked_again_and_its_statements_stay_unjudged(
    fake_model,
):
    log, _ = fake_model([failed(""), faith.Judgement(verdicts=[])])
    with pytest.raises(faith.JudgeUnreadable):
        run(faith.ask_model("c", []))
    assert [x for x in log if isinstance(x, tuple)] == [
        ("call", "low", log[0][2])
    ]  # once

    async def unreadable(context, items):
        raise faith.JudgeUnreadable("x")

    rows = run(faith.verdicts_for("c", ITEMS[:2], unreadable))
    assert [(r["verdict"], r["check"]) for r in rows] == [
        ("unjudged", "the judge's answer could not be read")
    ] * 2


def test_the_judge_identity_covers_how_it_answers():
    assert faith.JUDGE == {
        "model": "openai/gpt-oss-20b",
        "prompt": "faithfulness_judge.v1",
        "prompt_sha256": faith.PROMPT.sha256,
        "method": 1,
        "reasoning_effort": "low",
        "max_tokens": 3500,
    }


def test_the_verdicts_that_fit_are_kept_from_a_rejected_answer(fake_model):
    partial = json.dumps(
        {
            "verdicts": [
                {
                    "statement": 1,
                    "verdict": "supported",
                    "evidence": "x",
                    "reason": "r",
                },
                {"statement": 2, "verdict": "supported"},
            ]
        }
    )
    fake_model([failed(partial)])
    assert [v.statement for v in run(faith.ask_model("c", []))] == [1]
    assert faith.salvage("not json") == [] and faith.salvage('{"verdicts": 3}') == []


def test_out_of_daily_tokens_stops_the_judge_and_says_try_later(fake_model):
    fake_model(
        [
            limited(
                "Rate limit reached on tokens per day (TPD): Limit 200000. Please try again in 8m32.352s."
            )
        ]
    )
    with pytest.raises(
        faith.JudgeUnavailable, match="run the same command again later"
    ):
        run(faith.ask_model("c", []))


def test_a_per_minute_limit_is_waited_out(fake_model, monkeypatch):
    waited = []

    async def sleep(s):
        waited.append(s)

    monkeypatch.setattr(faith.asyncio, "sleep", sleep)
    fake_model(
        [
            limited(
                "Rate limit reached on tokens per minute. Please try again in 2.5s."
            ),
            faith.Judgement(verdicts=[]),
        ]
    )
    assert run(faith.ask_model("c", [])) == []
    assert waited == [3.5]


# ── End to end: the real pipeline, the cache, the judge ───────────────────────

REASONING = "Okta grew revenue 12.5% [Yahoo]. Okta holds ISO 27001 certification. Overall it looks stable."
SCORING = {
    "score": 75.0,
    "explanation": "Revenue growth is steady.",
    "evidence": [],
    "confidence": 0.9,
    "red_flags": ["Revenue fell 99% last year"],
}


def judge_answer(request) -> str:
    text = request["messages"][-1]["content"]
    verdicts = []
    for line in text.split("\nSTATEMENTS\n", 1)[1].splitlines():
        n, _, statement = line.partition(". ")
        if "ISO 27001" in statement:
            v = ("unsupported", "")
        elif "99%" in statement:
            v = ("contradicted", "Data provided")
        else:
            v = ("supported", "Vendor: Okta")
        verdicts.append(
            {"statement": int(n), "verdict": v[0], "evidence": v[1], "reason": "r"}
        )
    return json.dumps({"verdicts": verdicts})


class FakeGroq:
    """groq.AsyncGroq: prose for an analysis, a score for scoring, verdicts for the judge."""

    requests: ClassVar[list] = []

    def __init__(self, **_):
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request):
        from groq.types.chat import ChatCompletion

        type(self).requests.append(request)
        fmt = request.get("response_format")
        name = fmt["json_schema"]["name"] if fmt else None
        content = (
            judge_answer(request)
            if name == "Judgement"
            else json.dumps(SCORING)
            if fmt
            else REASONING
        )
        return ChatCompletion.model_validate(
            {
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": request["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 10,
                    "total_tokens": 20,
                },
            }
        )


class Live:
    async def financials(self, vendor):
        return {
            "industry": "Software",
            "ebitda": 2e9,
            "revenue_growth": 12.5,
            "_sources": {"revenue_growth": "Yahoo"},
        }

    async def compliance(self, vendor_name, industry):
        news = [
            {"source": "Reuters", "title": "Okta wins", "snippet": "deal", "date": ""}
        ]
        return {
            "ofac_status": "clear",
            "ofac_clear": True,
            "ofac_matches": [],
            "news_red_flags": [],
            "recent_news": news,
            "industry": industry,
        }

    async def certifications(self, vendor, step):
        return {
            "certifications_found": ["SOC2_Type2"],
            "certification_evidence_tiers": {"SOC2_Type2": "VERIFIED_REGISTRY"},
            "regulatory_frameworks_disclosed": [],
            "evidence": [],
            "sources_checked": ["EDGAR"],
            "edgar_cik": "1",
        }

    async def rag_context(self, vendor_name, industry, domain, org_id):
        return f"benchmarks for {domain}" if domain != "operational" else ""


@pytest.fixture
def replayed(tmp_path, monkeypatch):
    """A case recorded and replayed through the production pipeline; its run folder."""
    import groq

    async def no_wait(_):
        return None

    monkeypatch.setattr(pipeline, "asyncio", SimpleNamespace(sleep=no_wait))
    FakeGroq.requests = []
    monkeypatch.setattr(groq, "AsyncGroq", FakeGroq)
    snap = Snapshot(
        case_id=CASE["id"],
        vendor_name="Okta",
        identity=CASE["vendor_identity"],
        client_profile=PROFILE,
        org_id=harness.EVAL_ORG,
    )
    run(
        pipeline.collect(
            RecordingSource(Live(), snap),
            harness.vendor_of(CASE),
            PROFILE,
            harness.EVAL_ORG,
        )
    )
    snap.save(tmp_path / "snaps" / "case-x.json")
    record = run(
        harness.replay(
            CASE,
            root=tmp_path / "snaps",
            cache=harness.ResponseCache(tmp_path / "cache"),
        )
    )
    harness.write_run(record, tmp_path / "runs" / "T")
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "cache")
    monkeypatch.setattr(faith, "load_cases", lambda: {"case-x": CASE})
    monkeypatch.setattr(faith, "VALIDATION", tmp_path / "validation.json")
    return tmp_path / "runs" / "T"


def test_the_judge_reads_exactly_what_each_agent_was_sent(replayed):
    sent = {
        m["content"].split("Domain: ")[1].split()[0].lower(): m["content"]
        for r in FakeGroq.requests
        if "response_format" not in r
        for m in r["messages"]
    }
    record = json.loads((replayed / "case-x.json").read_text())
    rebuilt = faith.contexts(record, CASE)
    assert set(sent) == set(pipeline.AGENTS)
    assert rebuilt == sent  # byte for byte, the news and RAG context included
    assert (
        "Okta wins" in rebuilt["reputation"]
        and "benchmarks for financial" in rebuilt["financial"]
    )


def judge_calls():
    return [
        r
        for r in FakeGroq.requests
        if (r.get("response_format") or {}).get("json_schema", {}).get("name")
        == "Judgement"
    ]


def test_judging_a_run_writes_checked_verdicts_and_pays_for_each_answer_once(replayed):
    assert run(faith.judge_runs([replayed], "use")) == 0
    assert len(judge_calls()) == len(pipeline.AGENTS)
    judgment = json.loads((replayed / "faithfulness" / "case-x.json").read_text())
    assert judgment["judge"] == faith.JUDGE
    fin = judgment["agents"]["financial"]
    assert [(s["field"], s["verdict"]) for s in fin["statements"]] == [
        ("reasoning", "supported"),
        ("reasoning", "unsupported"),
        ("reasoning", "supported"),
        ("explanation", "supported"),
        ("red_flags", "contradicted"),
    ]
    assert (
        fin["counts"]["supported"] == 3
        and fin["score"] == 0.6
        and fin["faithful"] is False
    )

    # Already judged: nothing asked. Forced from the cache: nothing asked, same verdicts
    assert run(faith.judge_runs([replayed], "use")) == 0
    assert run(faith.judge_runs([replayed], "only", force=True)) == 0
    assert len(judge_calls()) == len(pipeline.AGENTS)
    again = json.loads((replayed / "faithfulness" / "case-x.json").read_text())
    assert again == judgment


def test_a_judgment_for_another_output_or_judge_is_not_counted(replayed, monkeypatch):
    run(faith.judge_runs([replayed], "use"))
    record = json.loads((replayed / "case-x.json").read_text())
    record["_path"] = str(replayed / "case-x.json")
    rep = faith.report([record])
    assert (
        rep["outputs_judged"] == 5
        and rep["score"] == 0.6
        and rep["contradiction_rate"] == 1.0
    )
    assert rep["validation"]["validated"] is False and rep["validation"][
        "summary"
    ].startswith("not measured")

    changed = json.loads(json.dumps(record))
    changed["agent_results"]["financial"]["reasoning"] = "Something else entirely."
    assert faith.report([changed])["outputs_judged"] == 0  # the whole file is stale
    monkeypatch.setattr(
        faith, "JUDGE", {**faith.JUDGE, "prompt": "faithfulness_judge.v2"}
    )
    assert faith.report([record])["outputs_not_judged"] == 5


def test_an_agent_the_judge_could_not_answer_is_recorded_and_judged_again(
    replayed, monkeypatch
):
    async def broken(context, items):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(faith, "ask_model", broken)
    assert run(faith.judge_runs([replayed], "use")) == 1
    judgment = json.loads((replayed / "faithfulness" / "case-x.json").read_text())
    assert judgment["agents"]["financial"]["error"] == "RuntimeError: connection reset"
    record = json.loads((replayed / "case-x.json").read_text())
    assert faith.fresh(judgment, record) is False  # so the next run tries again


def test_the_judge_stops_for_capacity_and_keeps_what_it_has(replayed, monkeypatch):
    async def spent(context, items):
        raise faith.JudgeUnavailable("out")

    monkeypatch.setattr(faith, "ask_model", spent)
    assert run(faith.judge_runs([replayed], "use")) == faith.EXIT_RETRY_LATER
    assert not (replayed / "faithfulness" / "case-x.json").exists()


def test_a_cache_only_judgment_never_asks_the_model(replayed):
    assert (
        run(faith.judge_runs([replayed], "only")) == 1
    )  # every agent: no stored answer
    assert judge_calls() == []


# ── The sample a person labels ────────────────────────────────────────────────


def fake_records(n: int):
    labels = ["APPROVE", "REVIEW", "REJECT"]
    cases = {
        f"case-{i:03}": {"id": f"case-{i:03}", "expected_recommendation": labels[i % 3]}
        for i in range(n)
    }
    output = {
        "reasoning": "Revenue grew. Debt is low.",
        "explanation": "Fine overall.",
        "red_flags": [],
    }
    records = {
        c: (
            Path(f"/runs/T/{c}.json"),
            {
                "case_id": c,
                "vendor_name": c,
                "run": {"at": "t"},
                "agent_results": {a: output for a in pipeline.AGENTS},
            },
        )
        for c in cases
    }
    return records, cases


def test_the_sample_is_six_outputs_per_agent_from_different_cases_and_reproducible():
    records, cases = fake_records(12)
    chosen = faith.sample(records, cases)
    assert len(chosen) == 30 and faith.sample(records, cases) == chosen
    for agent in pipeline.AGENTS:
        picked = [c for c, a in chosen if a == agent]
        assert len(set(picked)) == 6
        assert sorted(cases[c]["expected_recommendation"] for c in picked) == [
            "APPROVE",
            "APPROVE",
            "REJECT",
            "REJECT",
            "REVIEW",
            "REVIEW",
        ]
    uses = [sum(c == case for c, _ in chosen) for case in cases]
    assert max(uses) - min(uses) <= 1  # spread over the cases
    assert faith.sample(records, cases, seed=1) != chosen


def test_too_few_replayed_cases_is_an_error_that_says_what_to_do():
    records, cases = fake_records(5)
    with pytest.raises(faith.FaithfulnessError, match="replay more cases"):
        faith.sample(records, cases)


def test_a_failed_or_empty_output_is_never_sampled():
    records, cases = fake_records(8)
    for c in records:  # each record its own dict, so one agent can fail in one case
        records[c][1]["agent_results"] = dict(records[c][1]["agent_results"])
    records["case-000"][1]["agent_results"]["financial"] = None
    records["case-001"][1]["agent_results"]["financial"] = {
        "reasoning": "",
        "red_flags": [],
    }
    chosen = faith.sample(records, cases)
    assert {c for c, a in chosen if a == "financial"} == {
        f"case-00{i}" for i in range(2, 8)
    }
    assert {c for c, a in chosen if a == "compliance"} & {"case-000", "case-001"}


def test_the_sheet_is_blind_and_a_labelled_sheet_is_not_overwritten(
    tmp_path, monkeypatch
):
    records, cases = fake_records(12)
    folder = tmp_path / "runs" / "T"
    folder.mkdir(parents=True)
    for c, (_, r) in records.items():
        (folder / f"{c}.json").write_text(json.dumps(r))
    monkeypatch.setattr(faith, "load_cases", lambda: cases)
    monkeypatch.setattr(
        faith,
        "contexts",
        lambda r, c: {a: f"INPUT of {a} for {r['case_id']}" for a in pipeline.AGENTS},
    )
    out = tmp_path / "out"
    examples = faith.write_sheet([folder], out=out)
    rows = list(csv.DictReader((out / "labels.csv").open()))
    assert len(examples) == 30 and len(rows) == 30 * 3
    assert {r["label"] for r in rows} == {""}
    sheet = (out / "sheet.md").read_text()
    for ex in examples:
        assert ex["context"] in sheet
        assert all(s["text"] in sheet for s in ex["statements"])
    for word in faith.VERDICTS:  # the person and the judge use the same three labels
        assert f"**{word}**" in sheet and f"- {word}:" in faith.PROMPT.text

    rows[0]["label"] = "supported"
    with (out / "labels.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=faith.LABEL_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    with pytest.raises(faith.FaithfulnessError, match="already has labels"):
        faith.write_sheet([folder], out=out)
    faith.write_sheet([folder], out=out, force=True)


# ── Agreement with the person ─────────────────────────────────────────────────


def examples_of(sizes):
    return [
        {
            "id": f"case-{i}/financial",
            "context": "c",
            "statements": [
                {"n": n, "field": "reasoning", "text": f"s{i}.{n}"}
                for n in range(1, k + 1)
            ],
        }
        for i, k in enumerate(sizes)
    ]


def write_labels(path, examples, labels):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=faith.LABEL_COLUMNS)
        w.writeheader()
        for ex in examples:
            for s in ex["statements"]:
                w.writerow(
                    {
                        "example": ex["id"],
                        "statement": s["n"],
                        "field": "reasoning",
                        "text": s["text"],
                        "label": labels.get((ex["id"], s["n"]), ""),
                        "note": "",
                    }
                )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(example="case-9/financial"), "is not in"),
        (lambda r: r.update(text="edited"), "statement text differs"),
        (lambda r: r.update(label="maybe"), "is not one of"),
        (lambda r: r.update(statement="one"), "needs example and statement"),
    ],
)
def test_a_wrong_label_row_is_refused_with_its_line(tmp_path, change, message):
    examples = examples_of([2])
    write_labels(tmp_path / "l.csv", examples, {})
    rows = list(csv.DictReader((tmp_path / "l.csv").open()))
    change(rows[1])
    with (tmp_path / "l.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=faith.LABEL_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    with pytest.raises(faith.FaithfulnessError, match=message) as e:
        faith.read_labels(tmp_path / "l.csv", examples)
    assert ":3:" in str(e.value)


def test_labels_read_with_blanks_as_not_labelled_and_duplicates_refused(tmp_path):
    examples = examples_of([2])
    write_labels(tmp_path / "l.csv", examples, {("case-0/financial", 1): " Supported "})
    assert faith.read_labels(tmp_path / "l.csv", examples) == {
        ("case-0/financial", 1): "supported",
        ("case-0/financial", 2): None,
    }
    text = (tmp_path / "l.csv").read_text()
    (tmp_path / "l.csv").write_text(text + text.splitlines()[1] + "\n")
    with pytest.raises(faith.FaithfulnessError, match="appears twice"):
        faith.read_labels(tmp_path / "l.csv", examples)


def verdicts_for(examples, judge):
    return {
        ex["id"]: [{"verdict": judge[(ex["id"], s["n"])]} for s in ex["statements"]]
        for ex in examples
    }


def test_agreement_on_every_statement_validates_the_judge_when_enough_problems_were_flagged():
    examples = examples_of([4] * 10)
    human = {
        (ex["id"], s["n"]): ("unsupported" if s["n"] == 1 else "supported")
        for ex in examples
        for s in ex["statements"]
    }
    result = faith.agreement(examples, human, verdicts_for(examples, human))
    assert result["complete"] and result["validated"] and result["reasons"] == []
    assert (
        result["agreement"]["kappa"] == 1.0 and result["agreement"]["observed"] == 1.0
    )
    assert result["problems"] == {
        "flagged_by_person": 10,
        "caught_by_judge": 10,
        "recall": 1.0,
        "flagged_by_judge": 10,
        "precision": 1.0,
    }
    assert result["outputs"] == {"compared": 10, "same_verdict": 10}
    assert "**Validated**" in faith.agreement_text(result)


def test_a_judge_that_misses_problems_is_not_validated_even_when_it_mostly_agrees():
    examples = examples_of([10] * 10)
    human = {
        (ex["id"], s["n"]): ("unsupported" if s["n"] <= 2 else "supported")
        for ex in examples
        for s in ex["statements"]
    }
    judge = dict(human)
    for ex in examples[:5]:
        judge[(ex["id"], 1)] = judge[(ex["id"], 2)] = "supported"  # misses half
    result = faith.agreement(examples, human, verdicts_for(examples, judge))
    assert result["agreement"]["observed"] == 0.9
    assert result["problems"]["recall"] == 0.5
    assert not result["validated"]
    assert any("caught 50%" in r for r in result["reasons"])
    low, high = result["agreement"]["low"], result["agreement"]["high"]
    assert (
        low <= result["agreement"]["kappa"] <= high
    )  # the interval holds the estimate
    assert (
        faith.agreement(examples, human, verdicts_for(examples, judge))["agreement"]
        == result["agreement"]
    )


def test_unjudged_counts_as_disagreement_and_too_few_problems_cannot_validate():
    examples = examples_of([3] * 10)
    human = {
        (ex["id"], s["n"]): "supported" for ex in examples for s in ex["statements"]
    }
    human[("case-0/financial", 1)] = "contradicted"
    judge = dict(human)
    judge[("case-1/financial", 1)] = "unjudged"
    result = faith.agreement(examples, human, verdicts_for(examples, judge))
    assert result["agreement"]["observed"] == round(29 / 30, 4)
    assert any("only 1 statement(s) labelled" in r for r in result["reasons"])


def test_a_part_labelled_sheet_is_reported_but_not_validated():
    examples = examples_of([3] * 10)
    human = {(ex["id"], s["n"]): None for ex in examples for s in ex["statements"]}
    assert faith.agreement(
        examples, human, verdicts_for(examples, {k: "supported" for k in human})
    ) == {"complete": False, "labelled": 0, "statements_total": 30}
    assert "**Not measured**" in faith.agreement_text(
        {"labelled": 0, "statements_total": 30}
    )
    for ex in examples[:4]:
        for s in ex["statements"]:
            human[(ex["id"], s["n"])] = "supported"
    result = faith.agreement(
        examples, human, verdicts_for(examples, {k: "supported" for k in human})
    )
    assert not result["validated"]
    assert (
        "12 of 30 statements labelled" in result["reasons"]
        and "4 of 10 outputs labelled" in result["reasons"]
    )


def test_the_validation_holds_only_for_this_judge_and_these_examples(
    tmp_path, monkeypatch
):
    ex_path, labels_path, v_path = (
        tmp_path / "examples.json",
        tmp_path / "labels.csv",
        tmp_path / "v.json",
    )
    ex_path.write_text('{"examples": []}')
    labels_path.write_text("x")
    assert faith.validation_status(v_path, ex_path)["summary"].startswith(
        "not measured"
    )
    examples = examples_of([4] * 10)
    human = {
        (ex["id"], s["n"]): ("unsupported" if s["n"] == 1 else "supported")
        for ex in examples
        for s in ex["statements"]
    }
    result = faith.agreement(examples, human, verdicts_for(examples, human))
    faith.write_validation(result, labels_path, ex_path, v_path)
    status = faith.validation_status(v_path, ex_path)
    assert status["validated"] and status["summary"].startswith("validated: kappa 1.00")

    monkeypatch.setattr(faith, "JUDGE", {**faith.JUDGE, "model": "another"})
    assert "earlier judge" in faith.validation_status(v_path, ex_path)["summary"]
    monkeypatch.undo()
    ex_path.write_text('{"examples": [1]}')
    assert (
        "examples have changed" in faith.validation_status(v_path, ex_path)["summary"]
    )


def test_the_judge_prompt_is_registered_and_locked():
    from app.prompts import file_hashes, lock_problems, read_lock

    assert faith.PROMPT.id == "faithfulness_judge.v1"
    assert lock_problems(file_hashes(), read_lock()) == []


def test_the_reputation_input_keeps_the_order_its_requests_were_recorded_in():
    # The key order is part of the prompt text, so of every cached answer:
    # the news comes after the RAG context, where the agent used to add it
    collected = pipeline.Collected(
        vendor=CASE["vendor_identity"],
        financial_data={"revenue_growth": 1.0},
        industry="Software",
        compliance_data={"recent_news": [{"title": "t"}], "news_red_flags": []},
        certifications={},
        rag={"reputation": "benchmarks", "financial": ""},
    )
    before = json.dumps(collected.compliance_data)
    inputs = pipeline.agent_inputs(collected, "Okta", PROFILE)
    assert list(inputs["reputation"])[-2:] == ["rag_context", "recent_news"]
    assert inputs["reputation"]["recent_news"] == [{"title": "t"}]
    assert "rag_context" not in inputs["financial"]  # no context, no key
    assert json.dumps(collected.compliance_data) == before  # collected is not changed


def test_an_abbreviation_before_a_capital_or_a_number_does_not_end_a_sentence():
    assert faith.split_sentences(
        "Revenue is approx. 5 billion. It is led by Dr. Smith. Growth vs. Q3 is flat."
    ) == [
        "Revenue is approx. 5 billion.",
        "It is led by Dr. Smith.",
        "Growth vs. Q3 is flat.",
    ]


def test_a_changed_output_is_judged_again_and_only_it_costs_a_request(replayed):
    assert run(faith.judge_runs([replayed], "use")) == 0
    path = replayed / "case-x.json"
    record = json.loads(path.read_text())
    record["agent_results"]["financial"]["reasoning"] = (
        "Okta grew revenue 12.5% [Yahoo]."
    )
    path.write_text(json.dumps(record))
    assert run(faith.judge_runs([replayed], "use")) == 0
    assert (
        len(judge_calls()) == len(pipeline.AGENTS) + 1
    )  # the others came from the cache
    judgment = json.loads((replayed / "faithfulness" / "case-x.json").read_text())
    assert faith.fresh(judgment, record)
    assert len(judgment["agents"]["financial"]["statements"]) == 3


def test_a_run_record_whose_input_cannot_be_rebuilt_is_skipped_never_guessed(
    tmp_path, monkeypatch, capsys
):
    records, cases = fake_records(12)
    folder = tmp_path / "runs" / "T"
    folder.mkdir(parents=True)
    (tmp_path / "runs" / "empty").mkdir()  # a replay that stopped: skipped
    for c, (_, r) in records.items():
        (folder / f"{c}.json").write_text(json.dumps(r))
    old = tmp_path / "runs" / "A"
    old.mkdir()
    (old / "case-000.json").write_text(
        json.dumps({**records["case-000"][1], "run": {"at": "u"}, "old": True})
    )
    monkeypatch.setattr(faith, "load_cases", lambda: cases)

    def contexts(r, c):
        if r.get("old"):
            raise faith.FaithfulnessError("no usable collected input")
        return {a: f"INPUT {a}" for a in pipeline.AGENTS}

    monkeypatch.setattr(faith, "contexts", contexts)
    examples = faith.write_sheet(
        [folder, old, tmp_path / "runs" / "empty"], out=tmp_path / "out"
    )
    assert len(examples) == 30  # case-000 from its older, usable run
    assert "skipped 1 run record(s)" in capsys.readouterr().out
    with pytest.raises(faith.FaithfulnessError, match="no run records"):
        faith.load_records([tmp_path / "runs" / "empty"])


def test_the_judge_reports_a_record_it_cannot_rebuild_and_goes_on(replayed, capsys):
    path = replayed / "case-x.json"
    record = json.loads(path.read_text())
    del record["collected"]["vendor"]
    path.write_text(json.dumps(record))
    assert run(faith.judge_runs([replayed], "use")) == 1
    assert "not judged" in capsys.readouterr().err
    assert judge_calls() == []


def test_a_models_labels_never_validate_the_judge_however_well_it_agrees(tmp_path):
    examples = examples_of([4] * 10)
    human = {
        (ex["id"], s["n"]): ("unsupported" if s["n"] == 1 else "supported")
        for ex in examples
        for s in ex["statements"]
    }
    result = faith.agreement(examples, human, verdicts_for(examples, human), "model")
    assert result["agreement"]["kappa"] == 1.0 and not result["validated"]
    assert result["reasons"] == [
        (
            "the labels are a model's, not a person's: they measure how two models agree, "
            "and only a person's labels validate the judge"
        )
    ]
    text = faith.agreement_text(result)
    assert text.startswith("# Faithfulness judge against the labels (a model's)")
    ex_path, labels_path, v_path = (
        tmp_path / "e.json",
        tmp_path / "l.csv",
        tmp_path / "v.json",
    )
    ex_path.write_text("{}")
    labels_path.write_text("x")
    faith.write_validation(result, labels_path, ex_path, v_path)
    status = faith.validation_status(v_path, ex_path)
    assert not status["validated"]
    assert status["summary"].startswith(
        "not validated by people: the labels are a model's"
    )
    # A validation file that does not say who labelled does not count either
    data = json.loads(v_path.read_text())
    del data["labelled_by"]
    data["validated"] = True
    v_path.write_text(json.dumps(data))
    assert not faith.validation_status(v_path, ex_path)["validated"]
    with pytest.raises(faith.FaithfulnessError, match="labelled_by"):
        faith.agreement(examples, human, verdicts_for(examples, human), "someone")


def test_per_label_precision_recall_and_every_disagreement_are_reported():
    examples = examples_of([4])
    ex = examples[0]["id"]
    human = {
        (ex, 1): "supported",
        (ex, 2): "unsupported",
        (ex, 3): "contradicted",
        (ex, 4): "supported",
    }
    judge = {
        (ex, 1): "supported",
        (ex, 2): "supported",
        (ex, 3): "contradicted",
        (ex, 4): "unsupported",
    }
    judged = verdicts_for(examples, judge)
    judged[ex][1].update(judge_said="supported", reason="it is in the data", check=None)
    result = faith.agreement(examples, human, judged)
    assert result["per_label"] == {
        "supported": {
            "labelled": 2,
            "judged": 2,
            "agreed": 1,
            "precision": 0.5,
            "recall": 0.5,
        },
        "unsupported": {
            "labelled": 1,
            "judged": 1,
            "agreed": 0,
            "precision": 0.0,
            "recall": 0.0,
        },
        "contradicted": {
            "labelled": 1,
            "judged": 1,
            "agreed": 1,
            "precision": 1.0,
            "recall": 1.0,
        },
    }
    assert [
        (d["statement"], d["label"], d["judge"], d["text"])
        for d in result["disagreements"]
    ] == [
        (2, "unsupported", "supported", "s0.2"),
        (4, "supported", "unsupported", "s0.4"),
    ]
    text = faith.agreement_text(result)
    assert "| supported | 2 | 2 | 1 | 50% | 50% |" in text
    assert f"| {ex} #2 | unsupported | supported | s0.2 | it is in the data |" in text


def test_the_agreement_command_needs_to_be_told_who_labelled(capsys):
    with pytest.raises(SystemExit) as e:
        faith.main(["agreement"])
    assert e.value.code == 2
    assert "--labelled-by" in capsys.readouterr().err
