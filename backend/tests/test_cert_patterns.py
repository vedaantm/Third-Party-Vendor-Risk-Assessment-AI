"""
The pattern scan for certification mentions (app/services/certs/patterns.py,
ADR 0020): what each tracked certification matches, what it must not, and
how hits become the passages the judge reads.
"""

import json
from pathlib import Path

import pytest

from app.services.certs.fetch import html_to_text
from app.services.certs.patterns import (
    CERTS,
    LIST_CONTEXT_CHARS,
    LIST_MIN_CERTS,
    MAX_PASSAGE_CHARS,
    Page,
    cert_lists,
    certs_named,
    find_passages,
    in_cert_list,
    names_cert,
    normalize,
    regulations_named,
    soc2_type,
)

FIXTURES = Path(__file__).parent / "fixtures" / "cert_pages"
LABELS = json.loads((FIXTURES / "labels.json").read_text())


def fixture_page(name: str) -> Page:
    raw = (FIXTURES / name).read_text()
    text = (
        html_to_text(raw, "https://vendor.example/")[0]
        if name.endswith(".html")
        else raw
    )
    return Page(f"https://vendor.example/{name}", text)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("SOC 2 Type II", {"SOC2", "SOC2_Type2"}),
        ("SOC2 Type 2 report", {"SOC2", "SOC2_Type2"}),
        ("SOC-2 type-II", {"SOC2", "SOC2_Type2"}),
        ("Type II SOC 2 report", {"SOC2", "SOC2_Type2"}),
        ("SOC 2 Type I and Type II", {"SOC2", "SOC2_Type1", "SOC2_Type2"}),
        ("SOC 2 Type 1", {"SOC2", "SOC2_Type1"}),
        ("SOC 2®", {"SOC2"}),
        ("SOC 1, SOC 2 and SOC 3", {"SOC1", "SOC2", "SOC3"}),
        ("ISO/IEC 27001:2022", {"ISO27001"}),
        ("ISO 27001", {"ISO27001"}),
        ("ISO-27701", {"ISO27701"}),
        (
            "ISO 27001, 27017 and 27018 certifications",
            {"ISO27001", "ISO27017", "ISO27018"},
        ),
        ("ISO 9001 & 14001", {"ISO9001", "ISO14001"}),
        ("ISO/IEC 20000-1", {"ISO20000"}),
        ("ISO 42001 for AI management", {"ISO42001"}),
        ("PCI DSS Level 1", {"PCI_DSS"}),
        ("PCI-DSS v4.0", {"PCI_DSS"}),
        ("PCI Level 1 Service Provider", {"PCI_DSS"}),
        ("FedRAMP High", {"FedRAMP"}),
        ("Fed RAMP Moderate", {"FedRAMP"}),
        ("CSA STAR Level 2", {"CSA_STAR"}),
        ("NIST Cybersecurity Framework", {"NIST_CSF"}),
        ("NIST CSF 2.0", {"NIST_CSF"}),
    ],
)
def test_phrasings_vendors_use(text, expected):
    assert certs_named(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Our SOC is staffed around the clock",  # Security Operations Center
        "SOC II",  # roman numeral: SOC 2, never SOC 1
        "ISO 270011",  # not a standard number
        "ISO 27001, founded 2009, 500 staff",  # a list stops at the first non-number
        "a Type II diabetes study",
        "socially responsible",
        "PCI Express slots",
        "NIST guidance",
    ],
)
def test_lookalikes_are_not_certifications(text):
    named = certs_named(text)
    if text == "SOC II":
        assert named == {"SOC2"}
    elif text.startswith("ISO 27001,"):
        assert named == {"ISO27001"}
    else:
        assert named == set()


def test_a_soc2_type_needs_soc2_nearby():
    assert not names_cert(
        "SOC2_Type2", "SOC 2. Our ISO 27001 scope also covers the Type II controls"
    )
    assert names_cert("SOC2_Type2", "SOC 2 audit, Type II")


def test_every_tracked_cert_has_a_pattern_and_unknown_names_match_nothing():
    assert len(CERTS) == 20
    assert not names_cert("CBPR", "certified under the Global CBPR system")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("We comply with the GDPR and the CCPA.", {"GDPR", "CCPA"}),
        ("California Consumer Privacy Act and CPRA", {"CCPA"}),
        ("HIPAA-eligible services", {"HIPAA"}),
        ("Sarbanes-Oxley controls and SOX 404", {"SOX"}),
        ("Foreign Corrupt Practices Act", {"FCPA"}),
        ("ISO 27001 certified", set()),
    ],
)
def test_regulations_are_listed_separately(text, expected):
    assert regulations_named(text) == expected
    assert not certs_named(text) & {"GDPR", "CCPA", "HIPAA", "SOX", "FCPA"}


def test_normalize_collapses_space_and_plain_punctuation():
    assert (
        normalize("We’re  SOC 2 “certified” — yes\n")
        == 'We\'re SOC 2 "certified" - yes'
    )


# ── Passages ─────────────────────────────────────────────────────────────────


def test_the_whole_page_is_scanned_not_just_its_start():
    text = "Welcome. " * 6000 + "We hold ISO 27001 certification. " + "Thanks. " * 100
    [passage] = find_passages(Page("https://v.example/trust", text))
    assert "We hold ISO 27001 certification." in passage.text
    assert passage.certs == {"ISO27001"} and passage.url == "https://v.example/trust"


def test_nearby_hits_merge_and_distant_hits_stay_apart():
    near = "We hold SOC 2 Type II and ISO 27001."
    far = "filler " * 200
    passages = find_passages(Page("u", f"{near} {far} PCI DSS Level 1 provider."))
    assert [p.certs for p in passages] == [
        {"SOC2", "SOC2_Type2", "ISO27001"},
        {"PCI_DSS"},
    ]


def test_passages_are_whole_words_and_capped():
    text = " ".join(f"word{i} ISO 27001" for i in range(400))
    passages = find_passages(Page("u", text))
    for p in passages:
        assert len(p.text) <= MAX_PASSAGE_CHARS + 2 * 40  # cap plus word snapping
        assert p.text.split()[0].startswith(("word", "ISO", "27001"))


def test_a_page_without_mentions_has_no_passages():
    assert find_passages(Page("u", "We encrypt everything with AES-256.")) == []


@pytest.mark.parametrize("name", sorted(LABELS))
def test_every_labelled_mention_reaches_the_judge(name):
    """Recall of the scan: each certification a fixture is labelled with is in some passage."""
    passages = find_passages(fixture_page(name))
    in_passages = set().union(*(p.certs for p in passages)) if passages else set()
    assert set(LABELS[name]["holds"]) <= in_passages


def test_script_text_and_image_alt_text():
    """Badges count (alt text); script contents never do."""
    page = fixture_page("trust_center.html")
    assert "SOC 2 Type II" in page.text and "SOC 3" not in page.text


# ── The most precise SOC 2 type (ADR 0028) ────────────────────────────────


@pytest.mark.parametrize(
    "text, expected",
    [
        ("soc2-type-2 SOC 2 Type II", "SOC2_Type2"),
        ("Our SOC 2 (Type 2) report", "SOC2_Type2"),
        ("Type II SOC 2 report", "SOC2_Type2"),
        ("SOC 2 Type 1 report", "SOC2_Type1"),
        ("SOC 1 Type II/ISAE 3402 and SOC 2 Type II/ISAE 3000", "SOC2_Type2"),
        ("We hold SOC 2", None),
        # Both types named: which one the vendor holds is not said
        ("SOC 2 Type I and Type II", None),
        ("SOC 2 Type I, working towards Type II", None),
        ("SOC 2 Type II and SOC 1 Type I", None),
        # A type a few words away may be about something else
        ("SOC 2 audit, Type II", None),
    ],
)
def test_soc2_type(text, expected):
    assert soc2_type(text) == expected


# ── Lists of certification names: badge walls (ADR 0028) ─────────────────

BADGES = (
    "Quick links Workday Community Badges soc1-type-2 SOC 1 Type II soc2-type-2 "
    "SOC 2 Type II soc3 SOC 3 iso-27001 ISO 27001 iso-27701 ISO 27701 csa CSA sig "
    "SIG CSA STAR 1 fedramp-moderate FedRAMP Moderate. Our Philosophy We are committed"
)


def test_a_badge_wall_is_a_list():
    ((start, end),) = cert_lists(BADGES)
    assert BADGES[start:end].startswith("soc1-type-2 SOC 1")
    assert BADGES[start:end].endswith("FedRAMP")


@pytest.mark.parametrize(
    "text, quote",
    [
        (BADGES, "soc3 SOC 3"),
        (BADGES, "CSA STAR 1"),
        ("SOC 1 | SOC 2 | SOC 3 | ISO 27001", "SOC 3"),
        ("Compliance SOC 1 SOC 2 SOC 3 ISO 27001 PCI DSS", "soc 3"),
    ],
)
def test_a_name_in_a_list_has_the_list_as_evidence(text, quote):
    evidence = in_cert_list(text, quote)
    assert evidence is not None and quote.lower() in evidence.lower()
    assert evidence in text  # word for word
    assert len(certs_named(evidence)) >= LIST_MIN_CERTS


@pytest.mark.parametrize(
    "text, quote",
    [
        # Prose joins names with commas and "and": the old rule stands
        ("We help customers achieve SOC 1, SOC 2 and ISO 27001 readiness.", "SOC 1"),
        ("Our SOC 1 report. ISO 27001. SOC 3.", "SOC 3"),
        ("We hold SOC 3 and ISO 27001", "SOC 3"),  # two names are not a list
        ("SOC 1 SOC 2 " + "x" * 40 + " SOC 3", "SOC 3"),  # too far from the others
        (BADGES, "SOC 9"),
        (BADGES, ""),
    ],
)
def test_a_name_outside_a_list_is_not_evidence(text, quote):
    assert in_cert_list(text, quote) is None


def test_list_evidence_is_the_part_of_the_list_around_the_quote():
    wall = " ".join(
        f"iso-{n} ISO {n}"
        for n in (27001, 27017, 27018, 27701, 42001, 9001, 22301, 20000, 14001, 45001)
    )
    text = f"Badges {wall} soc3 SOC 3"
    evidence = in_cert_list(text, "soc3 SOC 3")
    assert evidence.endswith("soc3 SOC 3")
    assert len(evidence) <= LIST_CONTEXT_CHARS + len("soc3 SOC 3") + 20
