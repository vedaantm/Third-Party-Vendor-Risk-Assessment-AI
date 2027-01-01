"""
The certification judge (app/services/certs/judge.py, ADR 0020): a finding
is accepted only with status "holds" and a quote that is really in the
passage and really names the certification. The model is faked; the live
test runs the real one over the labelled fixtures.
"""

import asyncio
import json

import groq
import httpx
import pytest
from test_cert_patterns import LABELS, fixture_page

from app.services.certs import judge
from app.services.certs.judge import (
    Finding,
    Judgement,
    judge_pages,
    locate,
    select_passages,
    verify,
)
from app.services.certs.patterns import Page, Passage

TRUST = Page(
    "https://northwind.example/trust",
    "Certifications. We are ISO/IEC 27001:2022 certified. Our SOC 2 Type II report "
    "is available under NDA. We are pursuing FedRAMP Moderate. We comply with GDPR.",
)


def finding(cert, quote, status="holds", passage=1):
    return {"passage": passage, "certification": cert, "status": status, "quote": quote}


class FakeJudge:
    """Stands in for get_llm(...).with_structured_output(Judgement, ...)."""

    def __init__(self, *answers):
        self.answers = list(answers)  # Judgement dicts or exceptions, one per call
        self.calls, self.llm_kwargs, self.structured_kwargs = [], None, None

    def get_llm(self, **kwargs):
        self.llm_kwargs = kwargs
        self.models = [*getattr(self, "models", []), kwargs["model_id"]]
        return self

    max_tokens = 4000

    def model_copy(self, update):
        self.copies = [*getattr(self, "copies", []), update]
        return self

    def with_structured_output(self, schema, **kwargs):
        self.structured_kwargs = (schema, kwargs)
        return self

    async def ainvoke(self, messages):
        self.calls.append(messages)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return Judgement.model_validate(answer)


@pytest.fixture
def fake(monkeypatch):
    def install(*answers):
        f = FakeJudge(*answers)
        monkeypatch.setattr(judge, "get_llm", f.get_llm)
        return f

    return install


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(judge.asyncio, "sleep", sleep)
    return recorded


def run(pages, vendor="Northwind"):
    return asyncio.run(judge_pages(vendor, pages))


# ── What is accepted ─────────────────────────────────────────────────────────


def test_held_certifications_with_verified_quotes_are_accepted(fake):
    f = fake(
        {
            "findings": [
                finding("ISO27001", "We are ISO/IEC 27001:2022 certified."),
                finding(
                    "SOC2_Type2", "Our SOC 2 Type II report is available under NDA"
                ),
                finding(
                    "FedRAMP", "We are pursuing FedRAMP Moderate", status="in_progress"
                ),
            ]
        }
    )
    result = run([TRUST])
    assert result["certifications_found"] == ["ISO27001", "SOC2_Type2"]
    assert result["evidence"] == [
        'ISO27001 — "We are ISO/IEC 27001:2022 certified" [source: https://northwind.example/trust]',
        (
            'SOC2_Type2 — "Our SOC 2 Type II report is available under NDA" '
            "[source: https://northwind.example/trust]"
        ),
    ]
    assert result["regulatory_frameworks_disclosed"] == ["GDPR"]
    assert result["sources_checked"] == ["https://northwind.example/trust"]
    assert result["uncertain"] == []
    assert len(f.calls) == 1


def test_the_judge_call_uses_the_small_model_strict_schema_and_prompt(fake):
    f = fake({"findings": []})
    run([TRUST])
    assert f.llm_kwargs == {
        "model_id": "openai/gpt-oss-20b",
        "max_tokens": 4000,
        "reasoning_effort": "medium",
    }
    assert f.structured_kwargs == (Judgement, {"method": "json_schema", "strict": True})
    system, human = f.calls[0]
    assert system.content == judge.PROMPT.text and judge.PROMPT.id == "cert_judge.v2"
    assert "Vendor: Northwind" in human.content
    assert "Allowed certifications: SOC1, SOC2, SOC2_Type1" in human.content
    assert (
        '[1] (source: https://northwind.example/trust)\n<vendor_content passage="1">\n'
        in human.content
    )


PASSAGE = [
    Passage(
        "u",
        "Certifications: we are ISO 27001 certified. Our SOC 2 report is "
        "available to customers.",
        frozenset({"ISO27001", "SOC2"}),
    )
]


@pytest.mark.parametrize(
    "item, expected",
    [
        (
            finding("ISO27001", "we are ISO 27001 certified"),
            ("ISO27001", "we are ISO 27001 certified"),
        ),
        (
            finding("ISO27001", "  We are ISO 27001   certified.  "),
            ("ISO27001", "We are ISO 27001 certified"),
        ),
        # Invented or paraphrased evidence
        (finding("ISO27001", "we have held ISO 27001 since 2015"), None),
        # A real quote that names another certification
        (finding("ISO27001", "Our SOC 2 report is available to customers"), None),
        # Type claimed, quote names no type: kept as plain SOC 2
        (
            finding("SOC2_Type2", "Our SOC 2 report is available to customers"),
            ("SOC2", "Our SOC 2 report is available to customers"),
        ),
        (finding("ISO27001", "we are ISO 27001 certified", status="not_a_claim"), None),
        (
            finding("ISO27001", "we are ISO 27001 certified", status="not_the_vendor"),
            None,
        ),
        (finding("ISO27001", "we are ISO 27001 certified", status="expired"), None),
        # A wrong passage number: the quote is the evidence, found where it is
        # (ADR 0045)
        (
            finding("ISO27001", "we are ISO 27001 certified", passage=2),
            ("ISO27001", "we are ISO 27001 certified"),
        ),
        (
            finding("ISO27001", "we are ISO 27001 certified", passage=0),
            ("ISO27001", "we are ISO 27001 certified"),
        ),
        (finding("ISO27001", "we have held ISO 27001 since 2015", passage=2), None),
        (finding("ISO27001", "ISO 27001"), None),  # too short to be evidence
        (finding("CBPR", "we are ISO 27001 certified"), None),  # not a tracked name
    ],
)
def test_verify(item, expected):
    assert verify(Finding.model_validate(item), PASSAGE) == expected


TWO_PAGES = [
    Passage("https://v.example/blog", "We write about ISO 27001 a lot.", frozenset()),
    Passage(
        "https://v.example/trust", "soc1 SOC 1 soc2 SOC 2 iso ISO 27001", frozenset()
    ),
]


def test_a_misnumbered_quote_is_located_in_the_passage_that_holds_it():
    f = Finding.model_validate(finding("SOC1", "SOC 1", passage=1))
    assert locate(f, TWO_PAGES) is TWO_PAGES[1]
    # The badge rule reads the page the quote is really on
    assert verify(f, TWO_PAGES, frozenset({"https://v.example/trust"})) is not None
    assert verify(f, TWO_PAGES, frozenset({"https://v.example/blog"})) is None


def test_the_cited_passage_wins_when_both_hold_the_quote():
    both = [TWO_PAGES[1], TWO_PAGES[1]]
    f = Finding.model_validate(finding("SOC1", "SOC 1", passage=2))
    assert locate(f, both) is both[1]


def test_a_quote_in_no_passage_is_located_nowhere():
    f = Finding.model_validate(finding("ISO27001", "we hold ISO 27001", passage=7))
    assert locate(f, TWO_PAGES) is None


BADGE_WALL = [
    Passage(
        "https://compliance.example/",
        "Badges soc1-type-2 SOC 1 Type II soc2-type-2 SOC 2 Type II soc3 SOC 3 "
        "iso-27001 ISO 27001 csa CSA sig SIG CSA STAR 1. We help customers achieve "
        "ISO 9001. Our SOC 2 Type II report is available.",
        frozenset({"SOC1", "SOC2", "SOC2_Type2", "SOC3", "ISO27001", "CSA_STAR"}),
    )
]


@pytest.mark.parametrize(
    "item, expected",
    [
        # The model answered "SOC2"; its own quote says Type II
        (
            finding("SOC2", "soc2-type-2 SOC 2 Type II"),
            ("SOC2_Type2", "soc2-type-2 SOC 2 Type II"),
        ),
        (
            finding("SOC2", "Our SOC 2 Type II report is available"),
            ("SOC2_Type2", "Our SOC 2 Type II report is available"),
        ),
        # A badge too short to be evidence alone: the list around it is
        (
            finding("SOC3", "soc3 SOC 3"),
            (
                "SOC3",
                (
                    "soc1-type-2 SOC 1 Type II soc2-type-2 SOC 2 Type II soc3 SOC 3 "
                    "iso-27001 ISO 27001 csa CSA sig SIG CSA STAR"
                ),
            ),
        ),
        # A short quote in prose is still only a mention
        (finding("ISO9001", "ISO 9001"), None),
    ],
)
def test_verify_precision_and_badge_walls(item, expected):
    trust_page = frozenset({BADGE_WALL[0].url})
    assert verify(Finding.model_validate(item), BADGE_WALL, trust_page) == expected


def test_a_badge_counts_only_on_the_vendors_own_trust_page():
    # The same list on any other page may be a services menu
    badge = Finding.model_validate(finding("SOC3", "soc3 SOC 3"))
    assert verify(badge, BADGE_WALL) is None
    assert verify(badge, BADGE_WALL, frozenset({"https://other.example/"})) is None


def test_a_short_soc2_in_a_badge_list_keeps_its_plain_name():
    # The type comes from the model's own quote, not from the list's other badges
    passage = [
        Passage("u", "Badges SOC 1 SOC 2 SOC 3 ISO 27001 SOC 2 Type II", frozenset())
    ]
    soc2 = Finding.model_validate(finding("SOC2", "SOC 2"))
    cert, quote = verify(soc2, passage, frozenset({"u"}))
    assert cert == "SOC2" and "SOC 3" in quote


def test_judge_pages_reads_badges_on_the_trust_pages_it_is_given(fake):
    page = Page(BADGE_WALL[0].url, BADGE_WALL[0].text)
    answer = {"findings": [finding("SOC3", "soc3 SOC 3")]}
    fake(answer, answer)
    assert run([page])["certifications_found"] == []
    found = asyncio.run(judge_pages("Northwind", [page], frozenset({page.url})))
    assert found["certifications_found"] == ["SOC3"]
    assert found["evidence"][0].startswith('SOC3 — "soc1-type-2 SOC 1 Type II')


def test_plain_soc2_is_dropped_when_a_report_type_is_known(fake):
    page = Page("u", "We hold SOC 2 attestation. Our SOC 2 Type II report covers 2026.")
    fake(
        {
            "findings": [
                finding("SOC2", "We hold SOC 2 attestation"),
                finding("SOC2_Type2", "Our SOC 2 Type II report covers 2026"),
            ]
        }
    )
    assert run([page])["certifications_found"] == ["SOC2_Type2"]


def test_a_certification_is_reported_once(fake):
    fake(
        {
            "findings": [
                finding("ISO27001", "We are ISO/IEC 27001:2022 certified"),
                finding("ISO27001", "We are ISO/IEC 27001:2022 certified."),
            ]
        }
    )
    result = run([TRUST])
    assert (
        result["certifications_found"] == ["ISO27001"] and len(result["evidence"]) == 1
    )


# ── When the model is not called, or fails ───────────────────────────────────


def test_no_mentions_no_model_call(fake):
    f = fake(AssertionError("must not be called"))
    result = run([Page("u", "We encrypt data and comply with HIPAA.")])
    assert result["certifications_found"] == [] and f.calls == []
    assert result["regulatory_frameworks_disclosed"] == ["HIPAA"]


def test_model_failure_claims_nothing_and_says_so(fake):
    request = httpx.Request("POST", "https://api.groq.com")
    fake(groq.APIConnectionError(request=request))
    result = run([TRUST])
    assert result["certifications_found"] == [] and result["evidence"] == []
    assert result["uncertain"] == [
        (
            "Certification mentions were found but could not be checked "
            "(the AI model was unavailable); none are reported."
        )
    ]
    assert result["regulatory_frameworks_disclosed"] == ["GDPR"]  # needs no model


def test_a_short_rate_limit_is_waited_out(fake, sleeps):
    f = fake(
        RuntimeError("Error code: 429 - rate_limit_exceeded. Please try again in 2.5s"),
        {"findings": [finding("ISO27001", "We are ISO/IEC 27001:2022 certified")]},
    )
    assert run([TRUST])["certifications_found"] == ["ISO27001"]
    assert sleeps == [3.5] and len(f.calls) == 2


@pytest.mark.parametrize(
    "error",
    [
        "Error code: 429 - Limit 200000 on tokens per day (TPD). Please try again in 3m2s",
        "Error code: 429 - rate_limit_exceeded",  # no wait given
    ],
)
def test_a_daily_or_unknown_limit_is_not_waited_out(fake, sleeps, error):
    fake(RuntimeError(error))
    assert run([TRUST])["uncertain"] and sleeps == []


def test_rate_limit_retries_are_bounded(fake, sleeps):
    f = fake(RuntimeError("429 rate_limit_exceeded. try again in 1s"))
    assert run([TRUST])["uncertain"]
    assert len(f.calls) == 3 and len(sleeps) == 2


def groq_400(failed_generation):
    response = httpx.Response(
        400, request=httpx.Request("POST", "https://api.groq.com")
    )
    return groq.BadRequestError(
        "400",
        response=response,
        body={
            "error": {
                "code": "json_validate_failed",
                "failed_generation": failed_generation,
            }
        },
    )


def test_an_answer_rejected_for_one_bad_item_keeps_the_good_ones(fake):
    """Seen live: Groq rejected a whole answer because one item named "CBPR"."""
    partial = json.dumps(
        {
            "findings": [
                finding("ISO27001", "We are ISO/IEC 27001:2022 certified"),
                {"passage": "one", "certification": "SOC2"},  # does not fit the schema
                finding(
                    "CBPR", "certified under the CBPR system"
                ),  # fits, then fails verify
            ]
        }
    )
    f = fake(groq_400(partial))
    result = run([TRUST])
    assert result["certifications_found"] == ["ISO27001"] and len(f.calls) == 1


@pytest.mark.parametrize(
    "partial", ["", '{"findings": [', '["not", "an object"]', '{"findings": 3}']
)
def test_an_unreadable_rejected_answer_is_reported_unchecked(fake, partial):
    fake(groq_400(partial))
    result = run([TRUST])
    assert result["certifications_found"] == []
    assert result["uncertain"]  # says the mentions went unchecked


def test_an_unreadable_answer_is_retried_once_with_more_room(fake):
    f = fake(
        groq_400(""),
        {"findings": [finding("ISO27001", "We are ISO/IEC 27001:2022 certified")]},
    )
    assert run([TRUST])["certifications_found"] == ["ISO27001"]
    assert len(f.calls) == 2 and f.copies == [
        {"max_tokens": 8000, "reasoning_effort": "low"}
    ]


def test_unreadable_twice_is_reported_unchecked_after_one_retry(fake):
    f = fake(groq_400(""))
    assert run([TRUST])["uncertain"] and len(f.calls) == 2


# ── Choosing passages ────────────────────────────────────────────────────────


def test_select_passages_caps_per_certification_and_overall():
    iso = [Passage(f"u{i}", "ISO 27001", frozenset({"ISO27001"})) for i in range(5)]
    mixed = [
        Passage(f"m{i}", "x", frozenset({f"ISO{n}"}))
        for i, n in enumerate(
            [
                "9001",
                "14001",
                "45001",
                "13485",
                "22301",
                "20000",
                "42001",
                "27701",
                "27017",
                "27018",
                "27001",
            ]
        )
    ]
    chosen = select_passages(
        iso + mixed + [Passage("pci", "PCI DSS", frozenset({"PCI_DSS"}))] * 9
    )
    assert [p.url for p in chosen[:3]] == ["u0", "u1", "u2"]  # 3 per certification
    assert len(chosen) == judge.MAX_PASSAGES
    assert "m10" not in [p.url for p in chosen]  # ISO 27001 already has 3


def test_a_small_limit_keeps_every_certification_before_any_repeat():
    soc = [Passage(f"s{i}", "SOC 2", frozenset({"SOC2"})) for i in range(3)]
    iso = Passage("iso", "ISO 27001", frozenset({"ISO27001"}))
    pci = Passage("pci", "PCI DSS", frozenset({"PCI_DSS"}))
    chosen = select_passages([*soc, iso, pci], limit=3)
    assert [p.url for p in chosen] == ["s0", "iso", "pci"]  # page order kept


def test_with_room_to_spare_selection_is_unchanged():
    passages = [
        Passage(f"u{i}", "x", frozenset({c}))
        for i, c in enumerate(["SOC2", "SOC2", "ISO27001", "SOC2", "SOC2"])
    ]
    assert [p.url for p in select_passages(passages)] == ["u0", "u1", "u2", "u3"]


# ── The fallback chain (ADR 0021) ────────────────────────────────────────────

DAILY = (
    "Error code: 429 - Limit 100 on requests per day (RPD). Please try again in 14m24s"
)
QWEN = "qwen/qwen3.8-27b"


def many_mentions(n):
    """A page whose n sentences each name a different tracked certification."""
    names = [
        "ISO 9001",
        "ISO 14001",
        "ISO 45001",
        "ISO 13485",
        "ISO 22301",
        "ISO 20000",
        "ISO 42001",
        "ISO 27701",
        "ISO 27017",
        "ISO 27018",
        "ISO 27001",
        "PCI DSS",
    ][:n]
    return Page(
        "https://northwind.example/trust",
        (" filler" * 100 + " ").join(f"We are {name} certified." for name in names),
    )


def test_a_daily_limit_hands_the_judge_to_the_next_model(fake, sleeps):
    f = fake(
        RuntimeError(DAILY),
        {"findings": [finding("ISO27001", "We are ISO/IEC 27001:2022 certified")]},
    )
    result = run([TRUST])
    assert result["certifications_found"] == ["ISO27001"] and not result["uncertain"]
    assert f.models == [judge.JUDGE_MODEL, QWEN] and sleeps == []


def test_a_capped_model_gets_fewer_passages_and_its_numbering_is_checked(fake):
    page = many_mentions(12)
    # 8 of the 12 are sent, the first 8 in page order; ISO 27018 (the 10th)
    # is not among them, so a finding citing passage 10 is rejected
    f = fake(
        RuntimeError(DAILY),
        {
            "findings": [
                finding("ISO27018", "We are ISO 27018 certified", passage=10),
                finding("ISO27701", "We are ISO 27701 certified", passage=8),
            ]
        },
    )
    result = run([page])
    sent = f.calls[-1][1].content
    assert "[8]" in sent and "[9]" not in sent
    assert result["certifications_found"] == ["ISO27701"]


def test_the_primary_model_is_sent_every_passage(fake):
    f = fake({"findings": []})
    run([many_mentions(12)])
    assert f.models == [judge.JUDGE_MODEL] and "[12]" in f.calls[-1][1].content


def test_a_model_known_to_be_out_of_requests_is_not_called(fake, monkeypatch):
    import time

    from app.llm import capacity

    monkeypatch.setitem(
        capacity._local, judge.JUDGE_MODEL, capacity.Observation(100, 0, time.time())
    )
    f = fake({"findings": [finding("ISO27001", "We are ISO/IEC 27001:2022 certified")]})
    assert run([TRUST])["certifications_found"] == ["ISO27001"]
    assert f.models == [QWEN]


def test_every_model_out_of_requests_claims_nothing(fake, monkeypatch):
    import time

    from app.llm import capacity

    for model in (judge.JUDGE_MODEL, QWEN):
        monkeypatch.setitem(
            capacity._local, model, capacity.Observation(100, 0, time.time())
        )
    f = fake({"findings": [finding("ISO27001", "We are ISO/IEC 27001:2022 certified")]})
    result = run([TRUST])
    assert result["certifications_found"] == [] and result["uncertain"] == [
        judge.UNCHECKED
    ]
    assert not f.calls


def test_without_a_fallback_a_daily_limit_claims_nothing(fake, monkeypatch):
    monkeypatch.setattr(judge.settings, "cert_judge_fallback_models", "")
    f = fake(RuntimeError(DAILY), {"findings": []})
    assert run([TRUST])["uncertain"] == [judge.UNCHECKED]
    assert f.models == [judge.JUDGE_MODEL]


def test_other_failures_are_not_handed_over(fake):
    f = fake(ValueError("boom"), {"findings": []})
    assert run([TRUST])["uncertain"] == [judge.UNCHECKED]
    assert f.models == [judge.JUDGE_MODEL]


# ── Live: the real judge over the labelled fixtures ──────────────────────────


@pytest.mark.live
@pytest.mark.parametrize("name", sorted(LABELS))
def test_live_judge_on_labelled_pages(real_groq_key, name):
    label = LABELS[name]
    found = set(
        run([fixture_page(name)], vendor=label["vendor"])["certifications_found"]
    )
    assert set(label["holds"]) <= found, f"missed {set(label['holds']) - found}"
    assert not found & set(label["not"]), f"accepted {found & set(label['not'])}"


@pytest.mark.parametrize(
    "quote, reason",
    [
        ("ISO 27001", "too_short"),
        ("we have held ISO 27001 since 2015", "not_in_passage"),
    ],
)
def test_a_rejected_quote_says_why(quote, reason, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        assert (
            verify(Finding.model_validate(finding("ISO27001", quote)), PASSAGE) is None
        )
    assert f"'reason': '{reason}'" in caplog.text or f"reason={reason}" in caplog.text
