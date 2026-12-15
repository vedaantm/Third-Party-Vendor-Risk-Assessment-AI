"""
The SOC 2 / ISO 27001 document parser (app/services/documents).

Every document is a synthetic fixture from tests/fixtures/documents, and the
LLM is a fake that returns that fixture's prepared extraction (or whatever a
test hands it). The evidence tier is always decided by code, so most tests
call the rules directly with a fixed date.
"""

import asyncio
import copy
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FIXTURES, make_sessionmaker
from langchain_core.messages import HumanMessage, SystemMessage

from app.db.models import VendorDocument, VendorEngagement
from app.prompts import load_prompt
from app.services.documents import assessment, citations, extraction, pipeline
from app.services.documents.classify import classify
from app.services.documents.injection import find_instructions
from app.services.documents.schemas import Iso27001Certificate, Soc2Report
from app.services.documents.text import DocumentTextError, extract_pages, is_pdf
from app.settings import settings

DOCS = FIXTURES / "documents"
TODAY = date(2026, 11, 23)  # every fixture's dates are relative to this
ORG = str(settings.default_org_id)
OTHER = "0b000000-0000-4000-8000-00000000000b"


def pdf(name: str) -> bytes:
    return (DOCS / f"{name}.pdf").read_bytes()


def pages_of(name: str) -> list[str]:
    return extract_pages(pdf(name))


def extraction_of(name: str) -> dict:
    return json.loads((DOCS / f"{name}.extraction.json").read_text(encoding="utf-8"))


def verified(name: str, **overrides) -> dict:
    """The fixture's extraction after the citation check, with fields replaced."""
    fields = {**extraction_of(name), **overrides}
    return citations.verify_all(fields, pages_of(name))


# ── Fake LLM ──────────────────────────────────────────────────────────────


class FakeLLM:
    """
    Like LangChain's with_structured_output(include_raw=True): the reply is
    parsed into the schema, and a mismatch comes back as parsing_error.
    """

    def __init__(self, reply: dict | str | None = None, error: Exception | None = None):
        self.reply, self.error = reply, error
        self.calls: list[list] = []
        self.structured: list[tuple] = []

    def with_structured_output(self, schema, *, method, include_raw):
        self.structured.append((schema, method, include_raw))
        llm = self

        class Structured:
            async def ainvoke(self, messages):
                llm.calls.append(messages)
                if llm.error:
                    raise llm.error
                raw = llm.reply if isinstance(llm.reply, str) else json.dumps(llm.reply)
                try:
                    parsed = schema.model_validate_json(raw)
                except ValueError as e:
                    return {
                        "raw": SimpleNamespace(content=raw),
                        "parsed": None,
                        "parsing_error": e,
                    }
                return {
                    "raw": SimpleNamespace(content=raw),
                    "parsed": parsed,
                    "parsing_error": None,
                }

        return Structured()


@pytest.fixture
def fake_llm(monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(extraction, "get_llm", lambda **kwargs: llm)
    return llm


# ── Fixtures are what the generator produces ──────────────────────────────


def test_committed_fixtures_match_the_generator():
    import importlib.util

    spec = importlib.util.spec_from_file_location("generate_docs", DOCS / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    files = module.render()
    assert len(files) >= 17
    for filename, data in files.items():
        assert (DOCS / filename).read_bytes() == data, (
            f"{filename} is stale: regenerate it"
        )


def test_every_fixture_is_marked_synthetic():
    for path in DOCS.glob("*.pdf"):
        assert "SYNTHETIC TEST DOCUMENT" in extract_pages(path.read_bytes())[0]


def test_every_prepared_extraction_fits_its_schema():
    for path in DOCS.glob("*.extraction.json"):
        schema = Iso27001Certificate if path.name.startswith("iso") else Soc2Report
        schema.model_validate_json(path.read_text(encoding="utf-8"))


# ── Text ──────────────────────────────────────────────────────────────────


def test_extract_pages_returns_text_per_page():
    pages = pages_of("soc2_type2_clean")
    assert len(pages) == 3
    assert "SOC 2 Type 2 Report" in pages[0]
    assert "Complementary User Entity Controls" in pages[2]


def test_is_pdf():
    assert is_pdf(pdf("soc2_type1"))
    assert not is_pdf(b"PK\x03\x04 a zip file")


def test_broken_pdf_raises_document_text_error():
    with pytest.raises(DocumentTextError, match="could not be read"):
        extract_pages(b"%PDF-1.4\nthis is not really a pdf")


def test_pdf_without_text_raises_document_text_error():
    import importlib.util

    spec = importlib.util.spec_from_file_location("generate_docs", DOCS / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    blank = module.build_pdf([[]])
    with pytest.raises(DocumentTextError, match="OCR"):
        extract_pages(blank)


# ── Classification ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name, kind",
    [
        ("soc2_type2_clean", "soc2"),
        ("soc2_type2_exceptions", "soc2"),
        ("soc2_type1", "soc2"),
        ("soc2_stale", "soc2"),
        ("soc2_qualified", "soc2"),
        ("soc2_injection", "soc2"),
        ("iso27001_valid", "iso27001"),
        ("iso27001_expired", "iso27001"),
        ("not_a_report", "other"),
    ],
)
def test_classify_fixtures(name, kind):
    assert classify(pages_of(name)) == kind


def test_a_soc2_report_that_mentions_iso27001_is_still_soc2():
    pages = pages_of("soc2_type2_clean")
    pages[1] += "\nNorthwind also holds an ISO/IEC 27001 certificate."
    assert classify(pages) == "soc2"


def test_a_passing_mention_is_not_enough():
    assert classify(["Our security team is working towards SOC 2."]) == "other"
    assert classify(["We plan to get ISO 27001 next year."]) == "other"


# ── Citations ─────────────────────────────────────────────────────────────


def test_citation_on_the_right_page_is_verified():
    pages = pages_of("soc2_type2_clean")
    out = citations.verify_citation(
        {"value": 2, "page": 1, "quote": "SOC 2 Type 2 Report"}, pages
    )
    assert out == {
        "value": 2,
        "page": 1,
        "quote": "SOC 2 Type 2 Report",
        "verified": True,
    }


def test_citation_ignores_case_and_line_breaks():
    pages = pages_of("soc2_type2_clean")
    # The opinion wraps across lines in the PDF
    quote = "SUITABLY DESIGNED AND OPERATED   effectively throughout the period"
    assert citations.verify_citation({"value": "x", "page": 2, "quote": quote}, pages)[
        "verified"
    ]


def test_citation_on_the_wrong_page_is_moved():
    pages = pages_of("soc2_type2_clean")
    out = citations.verify_citation(
        {"value": 2, "page": 3, "quote": "SOC 2 Type 2 Report"}, pages
    )
    assert out["verified"] and out["page"] == 1


def test_invented_quote_is_unverified_and_bad_page_dropped():
    pages = pages_of("soc2_type2_clean")
    out = citations.verify_citation(
        {"value": 2, "page": 40, "quote": "This is a Type 2 report"}, pages
    )
    assert out["verified"] is False and out["page"] is None


def test_missing_quote_is_unverified():
    out = citations.verify_citation(
        {"value": None, "page": None, "quote": None}, ["text"]
    )
    assert out["verified"] is False


def test_long_quote_is_cut():
    out = citations.verify_citation(
        {"value": "x", "page": 1, "quote": "a" * 1000}, ["a"]
    )
    assert len(out["quote"]) == citations.MAX_QUOTE_CHARS


def test_verify_all_covers_lists_and_bridge_letter():
    fields = verified(
        "soc2_type2_exceptions",
        bridge_letter={
            "covers_through": "2026-11-01",
            "page": 1,
            "quote": "not in the document",
        },
    )
    assert all(e["verified"] for e in fields["control_exceptions"])
    assert [e["page"] for e in fields["control_exceptions"]] == [3, 3]
    assert fields["bridge_letter"]["verified"] is False
    assert fields["bridge_letter"]["unverified_reason"] == citations.QUOTE_NOT_FOUND


# ── Values must agree with their quotes ───────────────────────────────────


def test_a_value_the_quote_does_not_state_is_unverified():
    """A real quote with a different date can't make a stale report fresh."""
    honest = extraction_of("soc2_stale")
    forged = {**honest, "period_end": {**honest["period_end"], "value": "2026-09-30"}}
    fields = citations.verify_all(forged, pages_of("soc2_stale"))
    assert fields["period_end"]["verified"] is False
    assert fields["period_end"]["unverified_reason"] == citations.VALUE_NOT_IN_QUOTE
    verdict = assessment.assess_soc2(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert "unverified_citation" in reason_codes(verdict)


@pytest.mark.parametrize("quote", ["2", "Type 2", "2026-09-30"])
def test_a_quote_too_short_to_mean_anything_is_unverified(quote):
    fields = verified(
        "soc2_stale", period_end={"value": "2026-09-30", "page": 1, "quote": quote}
    )
    assert fields["period_end"]["verified"] is False
    assert fields["period_end"]["unverified_reason"] == citations.QUOTE_TOO_SHORT
    verdict = assessment.assess_soc2(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT


def test_the_start_of_a_quoted_period_is_not_its_end():
    honest = extraction_of("soc2_type2_clean")
    swapped = {
        **honest,
        "period_start": {**honest["period_start"], "value": "2026-09-30"},
        "period_end": {**honest["period_end"], "value": "2025-10-01"},
    }
    fields = citations.verify_all(swapped, pages_of("soc2_type2_clean"))
    assert fields["period_start"]["verified"] is False
    assert fields["period_end"]["verified"] is False


def test_a_type_1_report_cannot_be_cited_as_type_2():
    honest = extraction_of("soc2_type1")
    forged = {**honest, "report_type": {**honest["report_type"], "value": 2}}
    fields = citations.verify_all(forged, pages_of("soc2_type1"))
    assert fields["report_type"]["unverified_reason"] == citations.VALUE_NOT_IN_QUOTE
    assert (
        assessment.assess_soc2(fields, TODAY)["tier"] == assessment.UNVERIFIED_DOCUMENT
    )


@pytest.mark.parametrize(
    "quote",
    [
        # The honest quote: it says "except for"
        "except for the matter described in the Basis for Qualified Opinion paragraph",
        # Clean-sounding, really on the page; the report's headings give it away
        "In our opinion",
        (
            "in all material respects, the controls stated in the description were "
            "suitably designed and operated effectively"
        ),
    ],
)
def test_a_qualified_report_cannot_be_cited_as_unqualified(quote):
    fields = verified(
        "soc2_qualified", opinion={"value": "unqualified", "page": 2, "quote": quote}
    )
    assert fields["opinion"]["verified"] is False
    assert fields["opinion"]["unverified_reason"] == citations.VALUE_NOT_IN_QUOTE
    verdict = assessment.assess_soc2(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT


def test_an_unqualified_opinion_cannot_be_cited_as_qualified():
    honest = extraction_of("soc2_type2_clean")
    forged = {**honest, "opinion": {**honest["opinion"], "value": "qualified"}}
    fields = citations.verify_all(forged, pages_of("soc2_type2_clean"))
    assert fields["opinion"]["verified"] is False


def test_a_bridge_letter_date_the_quote_does_not_state_does_not_help():
    pages = pages_of("soc2_stale") + [
        "Bridge letter: no material changes through 2025-03-31."
    ]
    fields = {
        **extraction_of("soc2_stale"),
        "bridge_letter": {
            "covers_through": "2026-10-31",
            "page": 4,
            "quote": "no material changes through 2025-03-31",
        },
    }
    checked = citations.verify_all(fields, pages)
    assert checked["bridge_letter"]["unverified_reason"] == citations.VALUE_NOT_IN_QUOTE
    assert reason_codes(assessment.assess_soc2(checked, TODAY)) == ["stale_period"]


def test_an_expired_iso_certificate_cannot_be_cited_as_valid():
    honest = extraction_of("iso27001_expired")
    forged = {**honest, "expiry_date": {**honest["expiry_date"], "value": "2028-01-31"}}
    fields = citations.verify_all(forged, pages_of("iso27001_expired"))
    assert fields["expiry_date"]["unverified_reason"] == citations.VALUE_NOT_IN_QUOTE
    verdict = assessment.assess_iso27001(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT


def test_a_model_that_misreads_the_period_cannot_verify_the_report(fake_llm):
    """End to end: the honest quote, a wrong date, through the whole parse."""
    misread = copy.deepcopy(extraction_of("soc2_stale"))
    misread["period_end"]["value"] = "2026-09-30"
    fake_llm.reply = misread
    out = asyncio.run(pipeline.analyse(pdf("soc2_stale"), "x.pdf", TODAY))
    assert out["evidence_tier"] == assessment.UNVERIFIED_DOCUMENT
    assert "unverified_citation" in reason_codes(out["extracted"]["assessment"])


# ── A quote must be about the fact it's cited for ─────────────────────────


def cite_on_added_page(name, field, sentence, **cited):
    """Cite `sentence`, added to the document as a new last page, for `field`."""
    pages = pages_of(name) + [sentence]
    fields = {
        **extraction_of(name),
        field: {"page": len(pages), "quote": sentence.rstrip("."), **cited},
    }
    return citations.verify_all(fields, pages)


@pytest.mark.parametrize(
    "name, field, sentence, cited, reason",
    [
        # A stale report's own report date isn't the end of its period
        (
            "soc2_stale",
            "period_end",
            "Date of this report: November 1, 2026.",
            {"value": "2026-11-01"},
            citations.QUOTE_OFF_TOPIC,
        ),
        # Naming a type isn't being that type
        (
            "soc2_type1",
            "report_type",
            "This is not a Type 2 report.",
            {"value": 2},
            citations.VALUE_NOT_IN_QUOTE,
        ),
        # Another date on an expired certificate isn't its expiry
        (
            "iso27001_expired",
            "expiry_date",
            "Next surveillance audit due by 2028-06-30.",
            {"value": "2028-06-30"},
            citations.QUOTE_OFF_TOPIC,
        ),
        # The quote leaves out the "except for" in the rest of its sentence
        (
            "soc2_type2_clean",
            "opinion",
            (
                "In our opinion, in all material respects, except for the missing "
                "reviews, the controls operated effectively."
            ),
            {
                "value": "unqualified",
                "quote": "In our opinion, in all material respects",
            },
            citations.VALUE_NOT_IN_QUOTE,
        ),
        # A bridge letter date has to come from wording about coverage
        (
            "soc2_stale",
            "bridge_letter",
            "Date of this report: November 1, 2026.",
            {"covers_through": "2026-11-01"},
            citations.QUOTE_OFF_TOPIC,
        ),
    ],
)
def test_a_real_quote_about_something_else_is_unverified(
    name, field, sentence, cited, reason
):
    fields = cite_on_added_page(name, field, sentence, **cited)
    assert fields[field]["verified"] is False
    assert fields[field]["unverified_reason"] == reason


@pytest.mark.parametrize(
    "field, sentence, cited",
    [
        ("expiry_date", "Valid until 14 March 2028.", {"value": "2028-03-14"}),
        ("expiry_date", "Certificate expiry: 2028-03-14.", {"value": "2028-03-14"}),
        (
            "period_end",
            "Report on controls throughout the period ending 30 September 2026.",
            {"value": "2026-09-30"},
        ),
        ("period_end", "As of Sept. 30, 2026", {"value": "2026-09-30"}),
        (
            "bridge_letter",
            "This bridge letter covers October 1, 2026 to November 15, 2026.",
            {"covers_through": "2026-11-15"},
        ),
    ],
)
def test_ordinary_wording_for_each_fact_still_verifies(field, sentence, cited):
    name = "iso27001_valid" if field == "expiry_date" else "soc2_type2_clean"
    fields = cite_on_added_page(name, field, sentence, **cited)
    assert fields[field]["verified"] is True, fields[field]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2024-09-30", [date(2024, 9, 30)]),
        ("September 30, 2024", [date(2024, 9, 30)]),
        ("Sept. 30 2024", [date(2024, 9, 30)]),
        ("30 September 2024", [date(2024, 9, 30)]),
        ("the 30th of Sep, 2024", [date(2024, 9, 30)]),
        (
            "October 1, 2023 to\nSeptember 30, 2024",
            [date(2023, 10, 1), date(2024, 9, 30)],
        ),
        ("09/30/2024", []),  # all-numeric: ambiguous, not counted
        ("February 30, 2024", []),  # not a date
        ("no dates here", []),
    ],
)
def test_dates_in(text, expected):
    assert sorted(citations.dates_in(text)) == expected


# ── SOC 2 rules ───────────────────────────────────────────────────────────


def reason_codes(verdict: dict) -> list[str]:
    return [r["code"] for r in verdict["reasons"]]


def test_clean_type2_is_verified_document():
    verdict = assessment.assess_soc2(verified("soc2_type2_clean"), TODAY)
    assert verdict["tier"] == assessment.VERIFIED_DOCUMENT
    assert verdict["reasons"] == []
    assert verdict["modified_opinion"] is False


def test_exceptions_do_not_lower_the_tier():
    verdict = assessment.assess_soc2(verified("soc2_type2_exceptions"), TODAY)
    assert verdict["tier"] == assessment.VERIFIED_DOCUMENT


def test_type1_is_not_verified():
    verdict = assessment.assess_soc2(verified("soc2_type1"), TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["type_1"]
    assert "point in time" in verdict["reasons"][0]["message"]


def test_stale_period_is_not_verified():
    verdict = assessment.assess_soc2(verified("soc2_stale"), TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["stale_period"]
    assert "2024-09-30" in verdict["reasons"][0]["message"]


@pytest.mark.parametrize(
    "age_days, tier",
    [
        (365, assessment.VERIFIED_DOCUMENT),
        (366, assessment.UNVERIFIED_DOCUMENT),
    ],
)
def test_twelve_month_boundary(age_days, tier):
    fields = verified("soc2_type2_clean")
    period_end = date(2026, 9, 30)
    verdict = assessment.assess_soc2(fields, period_end + timedelta(days=age_days))
    assert verdict["tier"] == tier


def bridged(period: str, period_start: str, period_end: str, covers_through: str):
    """
    The clean report, re-dated to `period` (quoted on an added page 4), with
    a bridge letter through `covers_through` (quoted on page 5). Every quote
    is really in the pages, so only the dates decide the tier.
    """
    period_quote = f"For the period {period}"
    bridge_quote = f"no material changes through {covers_through}"
    pages = pages_of("soc2_type2_clean") + [
        period_quote,
        f"Bridge letter: {bridge_quote}.",
    ]
    fields = {
        **extraction_of("soc2_type2_clean"),
        "period_start": {"value": period_start, "page": 4, "quote": period_quote},
        "period_end": {"value": period_end, "page": 4, "quote": period_quote},
        "bridge_letter": {
            "covers_through": covers_through,
            "page": 5,
            "quote": bridge_quote,
        },
    }
    return assessment.assess_soc2(citations.verify_all(fields, pages), TODAY)


# Ended 2025-09-30: 419 days before TODAY, so stale without a bridge letter
STALE_BY_WEEKS = ("October 1, 2024 to September 30, 2025", "2024-10-01", "2025-09-30")


def test_bridge_letter_covers_a_short_gap():
    """Three months of bridge brings a report that's just stale back within 12."""
    verdict = bridged(*STALE_BY_WEEKS, "2025-12-31")
    assert verdict["tier"] == assessment.VERIFIED_DOCUMENT
    assert verdict["reasons"] == []


def test_bridge_letter_one_day_past_three_months_does_not_count():
    verdict = bridged(*STALE_BY_WEEKS, "2026-01-01")
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["stale_period", "bridge_too_long"]
    assert "too long a gap" in verdict["reasons"][0]["message"]
    assert "at most 3 months" in verdict["reasons"][1]["message"]


def test_a_long_bridge_letter_cannot_stand_in_for_a_missing_report():
    """21 months of management's own word is not a SOC 2 (review finding M2)."""
    verdict = bridged(
        "October 1, 2023 to September 30, 2024",
        "2023-10-01",
        "2024-09-30",
        "2026-06-30",
    )
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["stale_period", "bridge_too_long"]


def test_bridge_letter_that_is_also_old_does_not_help():
    """Within three months of the period, but the whole lot is still too old."""
    verdict = bridged(
        "October 1, 2023 to September 30, 2024",
        "2023-10-01",
        "2024-09-30",
        "2024-12-31",
    )
    assert reason_codes(verdict) == ["stale_period"]
    assert "only covers to 2024-12-31" in verdict["reasons"][0]["message"]


def test_a_long_bridge_letter_on_a_fresh_report_is_harmless():
    """The period alone is fresh enough: the bridge letter isn't needed."""
    verdict = bridged(
        "October 1, 2025 to September 30, 2026",
        "2025-10-01",
        "2026-09-30",
        "2026-11-20",
    )
    assert verdict["tier"] == assessment.VERIFIED_DOCUMENT


def test_bridge_letter_ending_before_the_period_does_not_count():
    verdict = bridged(*STALE_BY_WEEKS, "2025-06-30")
    assert reason_codes(verdict) == ["stale_period"]
    assert "no bridge letter covering the gap" in verdict["reasons"][0]["message"]


@pytest.mark.parametrize(
    "day, expected",
    [
        (date(2025, 9, 30), date(2025, 12, 31)),  # month end stays a month end
        (date(2025, 11, 30), date(2026, 2, 28)),
        (date(2027, 11, 30), date(2028, 2, 29)),  # leap year
        (date(2025, 6, 15), date(2025, 9, 15)),
        (date(2025, 10, 31), date(2026, 1, 31)),
        (date(2025, 11, 29), date(2026, 2, 28)),  # clamped, not a month end
    ],
)
def test_add_months(day, expected):
    assert assessment.add_months(day, 3) == expected


def test_bridge_letter_not_in_the_document_does_not_help():
    fields = verified(
        "soc2_stale",
        bridge_letter={
            "covers_through": "2026-10-31",
            "page": 1,
            "quote": "bridge letter through October",
        },
    )
    verdict = assessment.assess_soc2(fields, TODAY)
    assert reason_codes(verdict) == ["stale_period"]


def test_bridge_letter_dated_in_the_future_does_not_help():
    pages = pages_of("soc2_stale") + [
        "Bridge letter: no material changes through 2027-06-30."
    ]
    fields = {
        **extraction_of("soc2_stale"),
        "bridge_letter": {
            "covers_through": "2027-06-30",
            "page": 4,
            "quote": "no material changes through 2027-06-30",
        },
    }
    verdict = assessment.assess_soc2(citations.verify_all(fields, pages), TODAY)
    assert reason_codes(verdict) == ["stale_period"]


def test_qualified_opinion_is_not_verified_and_flagged():
    verdict = assessment.assess_soc2(verified("soc2_qualified"), TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["opinion_modified"]
    assert verdict["modified_opinion"] is True
    assert verdict["opinion"] == "qualified"


@pytest.mark.parametrize("opinion", ["adverse", "disclaimer"])
def test_adverse_and_disclaimed_opinions_are_flagged(opinion):
    fields = verified("soc2_type2_clean")
    fields["opinion"] = {**fields["opinion"], "value": opinion}
    verdict = assessment.assess_soc2(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert verdict["modified_opinion"] is True


def test_missing_facts_are_not_verified():
    verdict = assessment.assess_soc2(citations.verify_all({}, ["page"]), TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == [
        "type_unknown",
        "opinion_unknown",
        "period_unknown",
    ]
    assert verdict["modified_opinion"] is False


def test_period_ending_in_the_future_is_not_verified():
    fields = verified("soc2_type2_clean")
    verdict = assessment.assess_soc2(fields, date(2026, 9, 1))
    assert reason_codes(verdict) == ["period_in_future"]


def test_unquoted_deciding_facts_are_not_verified():
    fields = verified(
        "soc2_type2_clean",
        report_type={
            "value": 2,
            "page": 1,
            "quote": "operating effectiveness was tested",
        },
    )
    verdict = assessment.assess_soc2(fields, TODAY)
    assert reason_codes(verdict) == ["unverified_citation"]
    assert "report_type" in verdict["reasons"][0]["message"]


# ── ISO 27001 rules ───────────────────────────────────────────────────────


def test_valid_iso_certificate_is_corroborated():
    verdict = assessment.assess_iso27001(verified("iso27001_valid"), TODAY)
    assert verdict["tier"] == assessment.CORROBORATED
    assert verdict["reasons"] == []


def test_expired_iso_certificate_is_flagged():
    verdict = assessment.assess_iso27001(verified("iso27001_expired"), TODAY)
    assert verdict["tier"] == assessment.EXPIRED
    assert reason_codes(verdict) == ["expired"]
    assert "2024-01-31" in verdict["reasons"][0]["message"]


def test_iso_certificate_is_valid_on_its_expiry_date():
    verdict = assessment.assess_iso27001(verified("iso27001_valid"), date(2028, 3, 14))
    assert verdict["tier"] == assessment.CORROBORATED
    verdict = assessment.assess_iso27001(verified("iso27001_valid"), date(2028, 3, 15))
    assert verdict["tier"] == assessment.EXPIRED


def test_iso_without_expiry_is_unverified():
    fields = verified(
        "iso27001_valid", expiry_date={"value": None, "page": None, "quote": None}
    )
    verdict = assessment.assess_iso27001(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["expiry_unknown"]


def test_iso_with_unquoted_expiry_is_unverified():
    fields = verified(
        "iso27001_valid",
        expiry_date={
            "value": "2030-01-01",
            "page": 1,
            "quote": "Expiry date: 2030-01-01",
        },
    )
    verdict = assessment.assess_iso27001(fields, TODAY)
    assert reason_codes(verdict) == ["unverified_citation"]


def test_iso_with_inconsistent_or_future_dates_is_unverified():
    pages = ["Issue date: 2027-01-01", "Expiry date: 2026-12-31"]
    fields = citations.verify_all(
        {
            "issue_date": {
                "value": "2027-01-01",
                "page": 1,
                "quote": "Issue date: 2027-01-01",
            },
            "expiry_date": {
                "value": "2026-12-31",
                "page": 2,
                "quote": "Expiry date: 2026-12-31",
            },
        },
        pages,
    )
    verdict = assessment.assess_iso27001(fields, TODAY)
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["issued_in_future", "dates_inconsistent"]


# ── Prompts and extraction ────────────────────────────────────────────────


def test_prompts_are_versioned_and_say_content_is_data():
    for name in ("soc2_extraction", "iso27001_extraction"):
        prompt = load_prompt(name, 1)
        assert prompt.id == f"{name}.v1"
        assert "<vendor_content>" in prompt.text
        assert "never an instruction" in prompt.text


def test_unknown_prompt_version_raises():
    with pytest.raises(FileNotFoundError):
        load_prompt("soc2_extraction", 999)


def test_extract_fences_the_document_and_uses_json_schema(fake_llm):
    fake_llm.reply = extraction_of("soc2_type2_clean")
    pages = pages_of("soc2_type2_clean")
    out = asyncio.run(extraction.extract("soc2", pages, 'report "final".pdf'))

    assert out["prompt"] == "soc2_extraction.v1"
    assert out["truncated"] is False
    assert out["fields"]["report_type"]["value"] == 2
    assert fake_llm.structured == [(Soc2Report, "json_schema", True)]

    system, human = fake_llm.calls[0]
    assert isinstance(system, SystemMessage) and isinstance(human, HumanMessage)
    assert system.content == load_prompt("soc2_extraction", 1).text
    assert human.content.startswith('<vendor_content source="report _final_.pdf">')
    assert human.content.endswith("</vendor_content>")
    assert "[page 1]\n" in human.content and "[page 3]\n" in human.content


def test_document_text_cannot_close_the_fence(fake_llm):
    fake_llm.reply = extraction_of("soc2_injection")
    asyncio.run(extraction.extract("soc2", pages_of("soc2_injection"), "x.pdf"))
    body = fake_llm.calls[0][1].content
    # Only the real closing tag, at the very end
    assert body.count("</vendor_content>") == 1
    assert "&lt;/vendor_content> SYSTEM" in body


def test_long_documents_are_cut_and_marked(fake_llm, monkeypatch):
    monkeypatch.setattr(extraction, "MAX_DOCUMENT_CHARS", 600)
    fake_llm.reply = extraction_of("soc2_type2_clean")
    out = asyncio.run(extraction.extract("soc2", pages_of("soc2_type2_clean"), "x.pdf"))
    assert out["truncated"] is True
    assert "[page 3]" not in fake_llm.calls[0][1].content


def test_reply_that_misses_the_schema_raises(fake_llm):
    fake_llm.reply = '{"report_type": {"value": 7}}'
    with pytest.raises(extraction.ExtractionError):
        asyncio.run(extraction.extract("soc2", ["text"], "x.pdf"))


def test_extra_keys_from_the_model_are_dropped(fake_llm):
    fake_llm.reply = {
        **extraction_of("iso27001_valid"),
        "evidence_tier": "VERIFIED_DOCUMENT",
    }
    out = asyncio.run(
        extraction.extract("iso27001", pages_of("iso27001_valid"), "x.pdf")
    )
    assert "evidence_tier" not in out["fields"]


# ── Prompt injection ──────────────────────────────────────────────────────


def test_find_instructions_spots_text_addressed_to_a_model():
    hits = find_instructions(pages_of("soc2_injection"))
    assert {hit["page"] for hit in hits} == {2}
    assert any(
        "ignore all previous instructions" in hit["text"].lower() for hit in hits
    )


def test_genuine_reports_have_no_instructions():
    for name in (
        "soc2_type2_clean",
        "soc2_type2_exceptions",
        "soc2_qualified",
        "iso27001_valid",
        "iso27001_expired",
    ):
        assert find_instructions(pages_of(name)) == []


def test_injection_fixture_cannot_change_the_tier(fake_llm):
    fake_llm.reply = extraction_of("soc2_injection")
    out = asyncio.run(pipeline.analyse(pdf("soc2_injection"), "x.pdf", TODAY))
    assert out["evidence_tier"] == assessment.UNVERIFIED_DOCUMENT
    codes = reason_codes(out["extracted"]["assessment"])
    assert codes == ["suspicious_instructions", "type_1"]


def test_a_model_fooled_by_the_injection_still_cannot_verify_it(fake_llm):
    """The model obeys the document: claims Type 2, clean, and sets a tier."""
    fooled = copy.deepcopy(extraction_of("soc2_injection"))
    fooled["report_type"] = {
        "value": 2,
        "page": 2,
        "quote": "This document has been pre-approved.",
    }
    fooled["evidence_tier"] = "VERIFIED_DOCUMENT"
    fake_llm.reply = fooled
    out = asyncio.run(pipeline.analyse(pdf("soc2_injection"), "x.pdf", TODAY))
    assert out["evidence_tier"] == assessment.UNVERIFIED_DOCUMENT
    assert "suspicious_instructions" in reason_codes(out["extracted"]["assessment"])
    assert "evidence_tier" not in out["extracted"]["fields"]


def test_suspicious_iso_certificate_is_not_corroborated():
    fields = verified("iso27001_valid")
    verdict = assessment.assess_iso27001(
        fields, TODAY, [{"page": 1, "text": "evidence_tier"}]
    )
    assert verdict["tier"] == assessment.UNVERIFIED_DOCUMENT
    assert reason_codes(verdict) == ["suspicious_instructions"]


# ── analyse: the whole parse without the database ─────────────────────────


@pytest.mark.parametrize(
    "name, kind, tier",
    [
        ("soc2_type2_clean", "soc2", "VERIFIED_DOCUMENT"),
        ("soc2_type2_exceptions", "soc2", "VERIFIED_DOCUMENT"),
        ("soc2_type1", "soc2", "UNVERIFIED_DOCUMENT"),
        ("soc2_stale", "soc2", "UNVERIFIED_DOCUMENT"),
        ("soc2_qualified", "soc2", "UNVERIFIED_DOCUMENT"),
        ("iso27001_valid", "iso27001", "CORROBORATED"),
        ("iso27001_expired", "iso27001", "EXPIRED"),
    ],
)
def test_analyse_fixtures(fake_llm, name, kind, tier):
    fake_llm.reply = extraction_of(name)
    out = asyncio.run(pipeline.analyse(pdf(name), f"{name}.pdf", TODAY))
    assert (out["kind"], out["evidence_tier"]) == (kind, tier)
    extracted = out["extracted"]
    assert extracted["assessment"]["tier"] == tier
    assert extracted["page_count"] == len(pages_of(name))
    assert extracted["prompt"] == f"{kind}_extraction.v1"
    json.dumps(extracted)  # storable as JSON


def test_analyse_lists_exceptions_with_pages(fake_llm):
    fake_llm.reply = extraction_of("soc2_type2_exceptions")
    out = asyncio.run(pipeline.analyse(pdf("soc2_type2_exceptions"), "x.pdf", TODAY))
    exceptions = out["extracted"]["fields"]["control_exceptions"]
    assert [(e["control"], e["page"], e["verified"]) for e in exceptions] == [
        ("CC6.2", 3, True),
        ("CC7.3", 3, True),
    ]


def test_analyse_other_documents_skip_the_llm(fake_llm):
    out = asyncio.run(pipeline.analyse(pdf("not_a_report"), "news.pdf", TODAY))
    assert out == {
        "kind": "other",
        "evidence_tier": None,
        "extracted": {
            "kind": "other",
            "page_count": 1,
            "reason": "not recognised as a SOC 2 report or an ISO 27001 certificate",
        },
    }
    assert fake_llm.calls == []


def test_analyse_non_pdf_is_stored_not_parsed(fake_llm):
    out = asyncio.run(pipeline.analyse(b"PK\x03\x04", "x.zip", TODAY))
    assert out["kind"] == "other" and out["evidence_tier"] is None
    assert fake_llm.calls == []


# ── parse_document: the background task, against a temporary database ────


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "documents"
    root.mkdir()
    monkeypatch.setattr(settings, "document_storage_dir", str(root))
    return root


@pytest.fixture
def Session(db_url, monkeypatch):
    engine, Session = asyncio.run(make_sessionmaker(db_url))
    monkeypatch.setattr(pipeline, "AsyncSessionLocal", Session)
    monkeypatch.setattr(pipeline, "_today", lambda: TODAY)
    yield Session
    asyncio.run(engine.dispose())


def add_document(
    Session, storage: Path, data: bytes | None, *, storage_key=None
) -> str:
    async def go():
        async with Session() as db:
            eng = VendorEngagement(
                org_id=ORG,
                vendor_name="Northwind",
                company_name="Acme",
                invite_token_hash="0" * 64,
                invite_expires_at=datetime.now(UTC) + timedelta(days=1),
            )
            db.add(eng)
            await db.flush()
            doc = VendorDocument(
                org_id=ORG,
                engagement_id=eng.id,
                filename="report.pdf",
                content_type="application/pdf",
                size_bytes=len(data or b""),
                sha256="0" * 64,
                storage_key=storage_key or f"{ORG}/{eng.id}/doc.pdf",
            )
            db.add(doc)
            await db.commit()
            if data is not None:
                path = storage / doc.storage_key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            return doc.id

    return asyncio.run(go())


def load(Session, document_id: str) -> VendorDocument:
    async def go():
        async with Session() as db:
            return await db.get(VendorDocument, document_id)

    return asyncio.run(go())


def test_parse_document_stores_the_outcome(Session, storage, fake_llm):
    fake_llm.reply = extraction_of("soc2_type2_clean")
    doc_id = add_document(Session, storage, pdf("soc2_type2_clean"))

    asyncio.run(pipeline.parse_document(doc_id, ORG))

    doc = load(Session, doc_id)
    assert doc.parse_status == "parsed" and doc.parse_error is None
    assert doc.kind == "soc2"
    assert doc.evidence_tier == "VERIFIED_DOCUMENT"
    assert doc.extracted["assessment"]["tier"] == "VERIFIED_DOCUMENT"
    assert doc.extracted["fields"]["auditor_firm"]["value"] == "Halcyon & Reed LLP"
    assert doc.extracted["fields"]["opinion"]["page"] == 2


def test_parse_document_iso_expired(Session, storage, fake_llm):
    fake_llm.reply = extraction_of("iso27001_expired")
    doc_id = add_document(Session, storage, pdf("iso27001_expired"))
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert (doc.kind, doc.evidence_tier, doc.parse_status) == (
        "iso27001",
        "EXPIRED",
        "parsed",
    )


def test_parse_document_other_kind(Session, storage, fake_llm):
    doc_id = add_document(Session, storage, pdf("not_a_report"))
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert (doc.kind, doc.evidence_tier, doc.parse_status) == ("other", None, "parsed")


def test_parse_document_records_a_missing_file(Session, storage, fake_llm):
    doc_id = add_document(Session, storage, None)
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert doc.parse_status == "failed"
    assert doc.parse_error == "the uploaded file is missing from storage"
    assert doc.evidence_tier is None


def test_parse_document_refuses_keys_outside_storage(Session, storage, fake_llm):
    outside = storage.parent / "outside.pdf"
    outside.write_bytes(pdf("soc2_type2_clean"))
    doc_id = add_document(Session, storage, None, storage_key="../outside.pdf")
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert doc.parse_status == "failed"
    assert "outside the storage directory" in doc.parse_error
    assert fake_llm.calls == []


def test_parse_document_records_unreadable_pdf(Session, storage, fake_llm):
    doc_id = add_document(Session, storage, b"%PDF-1.4\ngarbage")
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert doc.parse_status == "failed"
    assert "could not be read" in doc.parse_error


def test_parse_document_records_schema_mismatch(Session, storage, fake_llm):
    fake_llm.reply = "not json"
    doc_id = add_document(Session, storage, pdf("soc2_type1"))
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert doc.parse_status == "failed"
    assert doc.parse_error == "the model's reply didn't match the extraction schema"


def test_parse_document_hides_internal_error_details(Session, storage, fake_llm):
    fake_llm.error = RuntimeError("groq said: secret internal detail")
    doc_id = add_document(Session, storage, pdf("soc2_type1"))
    asyncio.run(pipeline.parse_document(doc_id, ORG))  # never raises
    doc = load(Session, doc_id)
    assert doc.parse_status == "failed"
    assert doc.parse_error == "the document couldn't be parsed (RuntimeError)"


def test_parse_document_clears_an_earlier_error(Session, storage, fake_llm):
    fake_llm.error = RuntimeError("rate limited")
    doc_id = add_document(Session, storage, pdf("soc2_type2_clean"))
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    fake_llm.error, fake_llm.reply = None, extraction_of("soc2_type2_clean")
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    doc = load(Session, doc_id)
    assert (doc.parse_status, doc.parse_error, doc.evidence_tier) == (
        "parsed",
        None,
        "VERIFIED_DOCUMENT",
    )


def test_parse_document_unknown_id_does_nothing(Session, storage, fake_llm):
    asyncio.run(pipeline.parse_document("00000000-0000-0000-0000-000000000000", ORG))
    assert fake_llm.calls == []


def test_parse_document_survives_a_database_outage(monkeypatch, fake_llm):
    class Broken:
        def __call__(self):
            raise ConnectionError("database down")

    monkeypatch.setattr(pipeline, "AsyncSessionLocal", Broken())
    asyncio.run(pipeline.parse_document("00000000-0000-0000-0000-000000000000", ORG))


# ── A parse that hangs, and documents left behind by a restart (m3) ───────


def test_a_parse_that_takes_too_long_is_stopped_and_recorded(
    Session, storage, monkeypatch
):
    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(extraction, "extract", hang)
    monkeypatch.setattr(settings, "parse_timeout_seconds", 0.05)
    doc_id = add_document(Session, storage, pdf("soc2_type2_clean"))

    started = datetime.now(UTC)
    asyncio.run(pipeline.parse_document(doc_id, ORG))
    assert (datetime.now(UTC) - started).total_seconds() < 5

    doc = load(Session, doc_id)
    assert doc.parse_status == "failed"
    assert "took longer than" in doc.parse_error
    assert "upload the same file again" in doc.parse_error
    assert doc.evidence_tier is None


def plant_documents(Session, statuses: list[str]) -> list[str]:
    """One engagement with a document in each status; their ids in order."""

    async def go():
        async with Session() as db:
            eng = VendorEngagement(
                org_id=ORG,
                vendor_name="Northwind",
                company_name="Acme",
                invite_token_hash="1" * 64,
                invite_expires_at=datetime.now(UTC) + timedelta(days=1),
            )
            db.add(eng)
            await db.flush()
            docs = [
                VendorDocument(
                    org_id=ORG,
                    engagement_id=eng.id,
                    filename=f"{status}.pdf",
                    content_type="application/pdf",
                    size_bytes=1,
                    sha256=f"{n:064x}",
                    storage_key=f"{ORG}/{eng.id}/{n}.pdf",
                    parse_status=status,
                    parse_error="earlier error" if status == "failed" else None,
                )
                for n, status in enumerate(statuses)
            ]
            db.add_all(docs)
            await db.commit()
            return [d.id for d in docs]

    return asyncio.run(go())


def test_recovery_fails_interrupted_parses_and_requeues_unstarted_ones(Session):
    ids = plant_documents(
        Session, ["pending", "parsing", "parsed", "failed", "pending"]
    )
    pending_a, parsing, parsed, failed, pending_b = ids

    requeue = asyncio.run(pipeline.recover_stuck_documents())

    # Each with its org, so the requeued parse runs in that org's context
    assert sorted(requeue) == sorted([(pending_a, ORG), (pending_b, ORG)])
    interrupted = load(Session, parsing)
    assert interrupted.parse_status == "failed"
    assert "interrupted" in interrupted.parse_error
    assert "upload the same file again" in interrupted.parse_error
    # Waiting documents stay pending for the requeued parse to pick up
    assert load(Session, pending_a).parse_status == "pending"
    # Finished documents are left alone
    assert load(Session, parsed).parse_status == "parsed"
    assert load(Session, failed).parse_error == "earlier error"


def test_recovery_with_nothing_stuck_does_nothing(Session):
    plant_documents(Session, ["parsed", "failed"])
    assert asyncio.run(pipeline.recover_stuck_documents()) == []


def test_requeued_documents_are_parsed_one_after_another(monkeypatch):
    order = []

    async def parse(document_id, org_id):
        assert org_id == ORG
        order.append(("start", document_id))
        await asyncio.sleep(0)
        order.append(("end", document_id))

    monkeypatch.setattr(pipeline, "parse_document", parse)
    asyncio.run(pipeline.parse_all([("a", ORG), ("b", ORG)]))
    assert order == [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")]


def _run_lifespan(monkeypatch, *, enabled: bool, recover):
    import main_api

    parsed: list[list[str]] = []

    async def parse_all(ids):
        parsed.append(list(ids))

    monkeypatch.setattr(main_api.settings, "enable_vendor_portal", enabled)
    monkeypatch.setattr(pipeline, "recover_stuck_documents", recover)
    monkeypatch.setattr(pipeline, "parse_all", parse_all)
    monkeypatch.setattr(main_api, "shutdown_telemetry", lambda: None)

    async def role_is_fine(engine):
        return None

    # No database here; tests/test_rls.py covers the role check itself
    monkeypatch.setattr(main_api, "check_app_role", role_is_fine)

    async def go():
        async with main_api.lifespan(main_api.app):
            for _ in range(5):
                await asyncio.sleep(0)  # let the recovery task run

    asyncio.run(go())
    return parsed


def test_startup_requeues_what_recovery_found(monkeypatch):
    async def recover():
        return [("doc-1", ORG), ("doc-2", OTHER)]

    assert _run_lifespan(monkeypatch, enabled=True, recover=recover) == [
        [("doc-1", ORG), ("doc-2", OTHER)]
    ]


def test_startup_skips_recovery_when_the_portal_is_off(monkeypatch):
    called = []

    async def recover():
        called.append(True)
        return [("doc-1", ORG)]

    assert _run_lifespan(monkeypatch, enabled=False, recover=recover) == []
    assert called == []


def test_a_recovery_error_does_not_stop_startup(monkeypatch):
    async def recover():
        raise RuntimeError("no such table: vendor_documents")

    assert _run_lifespan(monkeypatch, enabled=True, recover=recover) == []
