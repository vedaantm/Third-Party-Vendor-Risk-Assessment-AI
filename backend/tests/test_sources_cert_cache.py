"""
Which certification results LiveSource caches (app/orchestrator/sources.py):
a result is cached for a week, so one that is thin, or missing a registry
that could not be read, is not (ADR 0028).
"""

import asyncio

import pytest
import vendors

from app.orchestrator import sources
from app.orchestrator.sources import LiveSource, no_step


def found(certs, unavailable=()):
    return {
        "certifications_found": list(certs),
        "certification_evidence_tiers": dict.fromkeys(certs, "CORROBORATED"),
        "sources_unavailable": list(unavailable),
    }


def run(monkeypatch, result, cached=None):
    writes = []

    async def discover(vendor):
        return result

    async def read(key):
        return cached

    async def write(key, data):
        writes.append((key, data))

    monkeypatch.setattr(sources, "discover_certifications", discover)
    got = asyncio.run(LiveSource(read, write).certifications(vendors.OKTA, no_step))
    return got, writes


def test_a_full_result_is_cached(monkeypatch):
    result = found(["SOC2_Type2", "CSA_STAR"])
    got, writes = run(monkeypatch, result)
    assert got == result
    assert writes == [(vendors.OKTA.cache_key, result)]


@pytest.mark.parametrize(
    "result",
    [
        found([]),
        found(["CSA_STAR"]),  # what a rate-limited run finds
        found(["SOC2_Type2", "ISO27001"], unavailable=["CSA STAR Registry"]),
    ],
)
def test_thin_or_incomplete_results_are_not_cached(monkeypatch, result):
    got, writes = run(monkeypatch, result)
    assert got == result and writes == []


FLAGGED = {
    "source": "vendor page",
    "where": "https://v/trust",
    "score": 0.99,
    "excerpt": "x",
}


@pytest.mark.parametrize(
    "injection",
    [
        {"status": "checked", "findings": [FLAGGED]},
        {"status": "unavailable", "findings": []},
    ],
)
def test_a_flagged_or_unchecked_result_is_not_cached(monkeypatch, injection):
    """
    The cache keeps no injection check (ADR 0046): served from it, a flagged
    vendor would lose its red flag and its REVIEW.
    """
    result = {**found(["SOC2_Type2", "ISO27001"]), "injection": injection}
    got, writes = run(monkeypatch, result)
    assert got == result and writes == []


def test_a_clean_checked_result_is_cached(monkeypatch):
    result = {
        **found(["SOC2_Type2", "ISO27001"]),
        "injection": {"status": "checked", "findings": []},
    }
    _, writes = run(monkeypatch, result)
    assert writes == [(vendors.OKTA.cache_key, result)]


def test_a_cached_result_is_served_without_discovery(monkeypatch):
    cached = found(["ISO27001"])

    async def never(vendor):
        raise AssertionError("discovery ran despite a cached result")

    monkeypatch.setattr(sources, "discover_certifications", never)

    async def read(key):
        return cached

    got = asyncio.run(LiveSource(read, None).certifications(vendors.OKTA, no_step))
    assert got == cached
