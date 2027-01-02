"""Priority lanes, per-org places and the shared intelligence cache (ADR 0050)."""

import asyncio

import pytest
from conftest import install_fake_redis

from app.db import tenant
from app.llm import ratelimit
from app.orchestrator import sources
from app.orchestrator.sources import LiveSource
from app.services.companies.identity import VendorIdentity
from app.settings import settings
from app.workflows import lanes

ORG = "00000000-0000-0000-0000-00000000000a"
OTHER = "00000000-0000-0000-0000-00000000000b"
VENDOR = VendorIdentity(name="Okta", company_id="wd:Q7082108", kind="listed")


def run(coro):
    return asyncio.run(coro)


# ── Lanes and places ──────────────────────────────────────


def test_each_lane_has_its_own_queue():
    assert lanes.queue("bulk") == "evaluations-bulk"
    with pytest.raises(ValueError):
        lanes.queue("vip")


def test_an_org_runs_at_most_its_cap_per_lane_and_others_are_not_held_up(monkeypatch):
    monkeypatch.setattr(settings, "org_max_running_evaluations", 2)

    async def go():
        install_fake_redis(monkeypatch)
        taken = [await lanes.take(ORG, "bulk", f"job-{i}", now=0.0) for i in range(3)]
        again = await lanes.take(ORG, "bulk", "job-0", now=0.0)  # a retried step
        other_org = await lanes.take(OTHER, "bulk", "job-x", now=0.0)
        other_lane = await lanes.take(ORG, "interactive", "job-y", now=0.0)
        await lanes.give_back(ORG, "bulk", "job-0")
        after_release = await lanes.take(ORG, "bulk", "job-2", now=0.0)
        # A dead worker's place runs out
        expired = await lanes.take(ORG, "bulk", "job-3", now=lanes.LEASE_SECONDS + 1)
        return taken, again, other_org, other_lane, after_release, expired

    taken, again, other_org, other_lane, after_release, expired = run(go())
    assert taken == [True, True, False]
    assert again and other_org and other_lane and after_release and expired


def test_without_redis_every_job_gets_a_place():
    assert run(lanes.take(ORG, "bulk", "job-0")) is True


def test_a_bulk_request_leaves_room_for_interactive_ones(monkeypatch):
    async def go():
        install_fake_redis(monkeypatch)
        with tenant.tenant_scope(ORG):
            with ratelimit.lane_scope("bulk"):
                first = await ratelimit.try_acquire("m", 5000, now=0.0)
                # 3,000 of 8,000 left, less than the 2,400 reserve + 1,000
                bulk = await ratelimit.try_acquire("m", 1000, now=0.0)
            interactive = await ratelimit.try_acquire("m", 1000, now=0.0)
        return first, bulk, interactive

    first, bulk, interactive = run(go())
    assert first == 0 and bulk > 0 and interactive == 0


# ── The shared intelligence cache ─────────────────────────


def test_public_facts_are_collected_once_for_every_org(monkeypatch):
    calls = []

    def financials(vendor):
        calls.append("financials")
        return {"market_cap": 1.0, "_sources": {"market_cap": "Yahoo"}}

    def compliance(name, industry=None):
        calls.append("compliance")
        return {"ofac_status": "clear", "ofac_clear": True, "recent_news": []}

    monkeypatch.setattr(sources, "scrape_vendor_financials", financials)
    monkeypatch.setattr(sources, "scrape_vendor_compliance", compliance)

    async def go():
        install_fake_redis(monkeypatch)
        first = LiveSource(shared_cache=True)
        second = LiveSource(shared_cache=True)
        got = [
            await first.financials(VENDOR),
            await second.financials(VENDOR),
            await first.compliance("Okta", "Technology"),
            await second.compliance("Okta", "Technology"),
        ]
        await LiveSource().financials(VENDOR)  # recording: always fresh
        return got

    got = run(go())
    assert got[0] == got[1] and got[2] == got[3]
    assert calls == ["financials", "compliance", "financials"]


def test_a_failed_collector_is_not_cached(monkeypatch):
    calls = []

    def compliance(name, industry=None):
        calls.append(1)
        return {"ofac_status": "unavailable", "ofac_clear": None}

    def financials(vendor):
        calls.append(1)
        return {"_sources": {}}  # every collector came back empty

    monkeypatch.setattr(sources, "scrape_vendor_compliance", compliance)
    monkeypatch.setattr(sources, "scrape_vendor_financials", financials)

    async def go():
        install_fake_redis(monkeypatch)
        live = LiveSource(shared_cache=True)
        for _ in range(2):
            await live.compliance("Okta", None)
            await live.financials(VENDOR)

    run(go())
    assert len(calls) == 4
