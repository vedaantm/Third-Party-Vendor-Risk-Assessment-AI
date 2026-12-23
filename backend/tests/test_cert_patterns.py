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
    MAX_PASSAGE_CHARS,
    Page,
    certs_named,
    find_passages,
    names_cert,
    normalize,
    regulations_named,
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
