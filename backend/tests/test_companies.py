"""
The company directory (app/services/companies/, ADR 0023): which company
is meant, decided by comparing names, aliases and tickers from Wikidata,
the SEC and GLEIF, never by a model. Sources are faked with recorded
shapes; nothing here reaches the network.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import fakeredis
import httpx
import pytest
from auth_tokens import OTHER_ORG, bearer
from test_api import _session, call

from app.db.models import Company
from app.services import companies
from app.services.companies import build, directory, gleif, refresh
from app.services.companies.directory import Entry, Index, normalise, primary_listing
from app.services.companies.exchanges import yahoo_symbol


@pytest.fixture
def Session(db_url, monkeypatch):
    """The API wired to a fresh database, as in test_api."""
    yield from _session(db_url, monkeypatch)


NYSE, NASDAQ, NSE, BSE, TSE, OTC = (
    "Q13677",
    "Q82059",
    "Q638740",
    "Q638398",
    "Q217475",
    "Q1930860",
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch):
    """Retries happen, but without real waiting; tests that check waits patch again."""
    monkeypatch.setattr(build.time, "sleep", lambda seconds: None)


# ── Yahoo symbols (each form measured against Yahoo on 2026-12-23) ───────────


@pytest.mark.parametrize(
    "ticker, exchange, symbol",
    [
        ("IBM", NYSE, "IBM"),
        ("BRK.B", NYSE, "BRK-B"),
        ("TCS", NSE, "TCS.NS"),
        ("6758", TSE, "6758.T"),
        ("700", "Q496672", "0700.HK"),  # Hong Kong pads to 4 digits
        ("ERIC B", "Q1019992", "ERIC-B.ST"),  # Nordic share classes take a dash
        ("SAP", "Q151139", "SAP.DE"),
        ("507685", BSE, None),  # BSE codes return no data on Yahoo
        ("BRK A", NYSE, None),  # a space Yahoo would not take
        ("X", "Q999999999", None),  # an exchange not in the table
        ("", NYSE, None),
    ],
)
def test_yahoo_symbol(ticker, exchange, symbol):
    assert yahoo_symbol(ticker, exchange) == symbol


# ── Building from the sources ─────────────────────────────────────────────────


def row(qid, ticker, exchange, label=None, **extra):
    r = {
        "item": {"value": f"http://www.wikidata.org/entity/{qid}"},
        "ticker": {"value": ticker},
        "exchange": {"value": f"http://www.wikidata.org/entity/{exchange}"},
    }
    if label:
        r["label"] = {"value": label}
    for key, value in extra.items():
        r[key] = {"value": value}
    return r


def alias(qid, text):
    return {
        "item": {"value": f"http://www.wikidata.org/entity/{qid}"},
        "alias": {"value": text},
    }


WD_ROWS = [
    row(
        "Q37156",
        "IBM",
        NYSE,
        "IBM",
        website="https://www.ibm.com/",
        lei="VGRQXHF3J8VDLUA7XE92",
        cik="51143",
        iso="US",
    ),
    row("Q37156", "6680", TSE, "IBM", website="https://www.ibm.com/", iso="US"),
    row(
        "Q13227919",
        "TCS",
        NSE,
        "Tata Consultancy Services",
        website="https://www.tcs.com/",
        iso="IN",
    ),
    row("Q7727445", "TCS", NYSE, "The Container Store", iso="US"),
    row("Q4457878", "TCSG", "Q2632892", "T-Bank", iso="RU"),
    row("Q1", "AAA", NYSE, None, mul="Mul Name Corp"),  # only a "mul" label
    row("Q2", "BBB", NYSE),  # no name at all: left out
    row("Q3", "CCC", NYSE, "Two LEIs", lei="AAAAAAAAAAAAAAAAAAAA"),
    row("Q3", "CCC", NYSE, "Two LEIs", lei="BBBBBBBBBBBBBBBBBBBB"),
]
WD_ALIASES = [
    alias("Q37156", "International Business Machines"),
    alias("Q13227919", "TCS"),
    alias("Q4457878", "TCS Group"),
]


def test_wikidata_records():
    records = build.wikidata_records(WD_ROWS, WD_ALIASES)
    ibm = records["Q37156"]
    assert ibm.names == ["IBM", "International Business Machines"]
    assert [(li.ticker, li.exchange_id) for li in ibm.listings] == [
        ("IBM", NYSE),
        ("6680", TSE),
    ]
    assert (ibm.cik, ibm.lei, ibm.country) == (
        "0000051143",
        "VGRQXHF3J8VDLUA7XE92",
        "US",
    )
    assert records["Q1"].name == "Mul Name Corp"
    assert "Q2" not in records
    assert records["Q3"].lei is None  # the source disagrees with itself: not used


SEC = {
    "fields": ["cik", "name", "ticker", "exchange"],
    "data": [
        [51143, "INTERNATIONAL BUSINESS MACHINES CORP", "IBM", "NYSE"],  # joins by CIK
        [1067491, "INFOSYS LTD", "INFY", "NYSE"],  # SEC only
        [1000001, "THE CONTAINER STORE GROUP", "TCS", "NYSE"],  # joins by ticker
        [1000002, "CCC HOLDINGS", "CCC", "Nasdaq"],  # no listing to join on
    ],
}


def test_sec_joins_by_cik_then_by_listing_and_adds_the_rest():
    merged = {
        r.company_id: r
        for r in build.merge_sec(build.wikidata_records(WD_ROWS, WD_ALIASES), SEC)
    }
    ibm = merged["wd:Q37156"]
    assert (
        "INTERNATIONAL BUSINESS MACHINES CORP" in ibm.names
        and ibm.sources[-1] == "sec:0000051143"
    )
    store = merged["wd:Q7727445"]
    assert store.cik == "0001000001"
    infosys = merged["sec:0001067491"]
    assert (infosys.name, infosys.cik) == ("INFOSYS LTD", "0001067491")
    assert [(li.ticker, li.exchange_id) for li in infosys.listings] == [("INFY", NYSE)]
    assert "sec:0001000002" in merged and merged["wd:Q3"].cik is None


def test_sec_does_not_join_when_two_wikidata_companies_share_the_listing():
    rows = [row("Q10", "DUP", NYSE, "Alpha"), row("Q11", "DUP", NYSE, "Beta")]
    sec = {"fields": SEC["fields"], "data": [[5, "DUP INC", "DUP", "NYSE"]]}
    merged = {
        r.company_id: r for r in build.merge_sec(build.wikidata_records(rows, []), sec)
    }
    assert merged["wd:Q10"].cik is None and merged["wd:Q11"].cik is None
    assert merged["sec:0000000005"].name == "DUP INC"


def test_sec_does_not_join_a_company_wikidata_gives_another_cik():
    rows = [row("Q10", "XYZ", NYSE, "Xyz", cik="999")]
    sec = {"fields": SEC["fields"], "data": [[5, "XYZ OTHER", "XYZ", "NYSE"]]}
    merged = {
        r.company_id: r for r in build.merge_sec(build.wikidata_records(rows, []), sec)
    }
    assert merged["wd:Q10"].cik == "0000000999" and "sec:0000000005" in merged


def test_sec_does_not_join_by_a_cik_two_wikidata_companies_claim():
    rows = [
        row("Q20", "ONE", NYSE, "One", cik="77"),
        row("Q21", "TWO", NYSE, "Two", cik="77"),
    ]
    sec = {"fields": SEC["fields"], "data": [[77, "THREE CORP", "THREE", "NYSE"]]}
    merged = {
        r.company_id: r for r in build.merge_sec(build.wikidata_records(rows, []), sec)
    }
    assert "sec:0000000077" not in merged["wd:Q20"].sources
    assert "sec:0000000077" not in merged["wd:Q21"].sources
    assert merged["sec:0000000077"].name == "THREE CORP"


def sources_transport(listings=WD_ROWS, aliases=WD_ALIASES, sec=SEC, fail=None):
    def answer(request):
        if fail and fail in str(request.url):
            return httpx.Response(500)
        if "wikidata" in str(request.url):
            body = request.content.decode()
            rows = aliases if "altLabel" in body else listings
            return httpx.Response(200, json={"results": {"bindings": rows}})
        return httpx.Response(200, json=sec)

    return httpx.MockTransport(answer)


def test_fetch_reads_and_merges_every_source(monkeypatch):
    monkeypatch.setattr(build, "MIN_WIKIDATA_COMPANIES", 1)
    monkeypatch.setattr(build, "MIN_SEC_COMPANIES", 1)
    with httpx.Client(transport=sources_transport()) as client:
        records = build.fetch(client)
    assert {"wd:Q37156", "sec:0001067491"} <= {r.company_id for r in records}


@pytest.mark.parametrize("fail", ["wikidata", "sec.gov"])
def test_a_failed_source_is_an_error_not_a_partial_directory(monkeypatch, fail):
    monkeypatch.setattr(build, "MIN_WIKIDATA_COMPANIES", 1)
    monkeypatch.setattr(build, "MIN_SEC_COMPANIES", 1)
    with (
        httpx.Client(transport=sources_transport(fail=fail)) as client,
        pytest.raises(build.SourceError, match="could not be read"),
    ):
        build.fetch(client)


@pytest.mark.parametrize("small", ["Wikidata", "SEC"])
def test_a_source_much_smaller_than_expected_is_refused(monkeypatch, small):
    # Only the other source's minimum is lowered, so each check is tested alone.
    other = "MIN_SEC_COMPANIES" if small == "Wikidata" else "MIN_WIKIDATA_COMPANIES"
    monkeypatch.setattr(build, other, 1)
    with (
        httpx.Client(transport=sources_transport()) as client,
        pytest.raises(build.SourceError, match=rf"{small}.*expected at least"),
    ):
        build.fetch(client)


# ── Writing the directory ─────────────────────────────────────────────────────


def records():
    return build.merge_sec(build.wikidata_records(WD_ROWS, WD_ALIASES), SEC)


def count(Session):
    async def go():
        async with Session() as s:
            from sqlalchemy import func, select

            return (
                await s.execute(select(func.count()).select_from(Company))
            ).scalar_one()

    return run(go())


def write(Session, recs, **kw):
    async def go():
        async with Session() as s:
            return await refresh.write(s, recs, **kw)

    return run(go())


def test_write_replaces_the_whole_directory(Session):
    write(Session, records())
    write(Session, records()[:-1])
    assert count(Session) == len(records()) - 1


def test_a_much_smaller_directory_is_refused_unless_forced(Session):
    write(Session, records())
    with pytest.raises(refresh.RefreshRefused, match="a fifth"):
        write(Session, records()[:2])
    assert count(Session) == len(records())  # the old one is kept
    write(Session, records()[:2], force=True)
    assert count(Session) == 2


def test_two_records_with_one_id_are_refused(Session):
    recs = records()
    with pytest.raises(refresh.RefreshRefused, match="share a company_id"):
        write(Session, [*recs, recs[0]])


def test_a_failed_write_keeps_the_old_directory(Session):
    write(Session, records())
    broken = records()
    broken[0].names = object()  # cannot be stored as JSON
    with pytest.raises(Exception):  # noqa: B017 - whatever the driver raises
        write(Session, broken)
    assert count(Session) == len(records())


# ── Looking up ────────────────────────────────────────────────────────────────


def index():
    entries = []
    for r in records():
        entries.append(
            Entry(
                r.company_id,
                r.name,
                tuple(r.names),
                r.country,
                r.cik,
                r.lei,
                tuple(r.websites),
                tuple(li.as_dict() for li in r.listings),
            )
        )
    return Index.build(entries, datetime.now(UTC))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("International Business Machines Corp.", "international business machines"),
        ("The Container Store Group, Inc.", "container store"),
        ("IBM", "ibm"),
    ],
)
def test_normalise(text, expected):
    assert normalise(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "IBM",
        "ibm",
        "International Business Machines",
        "INTERNATIONAL BUSINESS MACHINES CORP",
    ],
)
def test_an_acronym_or_full_name_resolves_to_one_company(text):
    [ibm] = index().resolve(text)
    assert ibm.company_id == "wd:Q37156"


def test_a_name_several_companies_share_is_ambiguous_never_decided():
    found = {e.company_id for e in index().resolve("TCS")}
    # Tata Consultancy (alias "TCS"), The Container Store (NYSE: TCS), and
    # T-Bank (alias "TCS Group": "Group" is a legal suffix, so it is "TCS" too)
    assert found == {"wd:Q13227919", "wd:Q7727445", "wd:Q4457878"}


def test_an_unknown_name_resolves_to_nothing():
    assert index().resolve("Vanta") == []


def test_search_ranks_exact_names_then_tickers_then_prefixes():
    ids = [e.company_id for e in index().search("tcs")]
    assert set(ids[:2]) == {"wd:Q13227919", "wd:Q4457878"}  # names: "TCS", "TCS Group"
    assert ids[2] == "wd:Q7727445"  # then the ticker TCS
    assert [e.company_id for e in index().search("consultancy")] == ["wd:Q13227919"]
    assert index().search("  ") == []


def test_primary_listing_prefers_home_then_us_then_table_order():
    ibm = index().get("wd:Q37156")
    assert primary_listing(ibm)["yahoo_symbol"] == "IBM"  # US company, NYSE
    tcs = index().get("wd:Q13227919")
    assert primary_listing(tcs)["yahoo_symbol"] == "TCS.NS"
    tokyo_only_us_company = Entry(
        "x",
        "X",
        ("X",),
        "US",
        None,
        None,
        (),
        (
            {"ticker": "6680", "exchange_id": TSE, "yahoo_symbol": "6680.T"},
            {"ticker": "XX", "exchange_id": NYSE, "yahoo_symbol": "XX"},
        ),
    )
    assert primary_listing(tokyo_only_us_company)["ticker"] == "XX"
    unpriced = Entry(
        "y",
        "Y",
        ("Y",),
        "IN",
        None,
        None,
        (),
        ({"ticker": "507685", "exchange_id": BSE, "yahoo_symbol": None},),
    )
    assert primary_listing(unpriced) is None


def test_status():
    assert Index().status() == {
        "ready": False,
        "companies": 0,
        "refreshed_at": None,
        "stale": True,
    }
    old = Index.build([], datetime.now(UTC) - timedelta(days=45))
    assert old.status()["stale"] is True
    assert index().status()["ready"] is True and index().status()["stale"] is False


def test_load_reads_the_database_and_reloads_after_a_refresh(Session, caplog):
    async def load(force=False):
        async with Session() as s:
            return await directory.load(s, force=force)

    with caplog.at_level(logging.ERROR):
        assert run(load()).status()["ready"] is False  # nothing written yet
    write(Session, records())
    loaded = run(load(force=True))
    assert loaded.get("wd:Q37156").name == "IBM"
    write(Session, records()[:-1])
    assert len(run(load(force=True)).entries) == len(records()) - 1


# ── GLEIF ─────────────────────────────────────────────────────────────────────


def gleif_record(lei, name, country="US", status="ACTIVE", registration="ISSUED"):
    return {
        "id": lei,
        "attributes": {
            "entity": {
                "legalName": {"name": name},
                "status": status,
                "legalAddress": {"country": country},
                "otherNames": [],
            },
            "registration": {"status": registration},
        },
    }


def gleif_answers(monkeypatch, *records, status=200):
    seen = []

    def answer(request):
        seen.append(dict(request.url.params))
        return httpx.Response(status, json={"data": list(records)})

    monkeypatch.setattr(gleif, "_transport", httpx.MockTransport(answer))
    return seen


def test_gleif_search_keeps_active_companies_only(monkeypatch):
    gleif_answers(
        monkeypatch,
        gleif_record("969500Z1VGYHPCLQ6K69", "VANTA", "FR", registration="LAPSED"),
        gleif_record("AAAAAAAAAAAAAAAAAAAA", "VANTA GONE", status="INACTIVE"),
    )
    [found] = run(gleif.search("Vanta"))
    assert found["company_id"] == "lei:969500Z1VGYHPCLQ6K69"
    assert (found["kind"], found["country"], found["registration_status"]) == (
        "registered",
        "FR",
        "LAPSED",
    )


def test_gleif_answers_are_cached_for_a_day(monkeypatch):
    fake = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def redis():
        return fake

    from app.services import cache

    monkeypatch.setattr(cache, "_get_redis", redis)
    seen = gleif_answers(
        monkeypatch, gleif_record("969500Z1VGYHPCLQ6K69", "VANTA", "FR")
    )
    run(gleif.search("Vanta"))
    run(gleif.search("  vanta "))
    assert len(seen) == 1
    assert 0 < run(fake.ttl("vendoriq:gleif:search:vanta")) <= gleif.CACHE_SECONDS


@pytest.mark.parametrize("status", [429, 500])
def test_gleif_refusing_is_unavailable(monkeypatch, status):
    gleif_answers(monkeypatch, status=status)
    with pytest.raises(gleif.Unavailable):
        run(gleif.search("Vanta"))


def test_gleif_get_checks_the_lei_before_asking(monkeypatch):
    seen = gleif_answers(
        monkeypatch,
        gleif_record(
            "VGRQXHF3J8VDLUA7XE92", "INTERNATIONAL BUSINESS MACHINES CORPORATION"
        ),
    )
    assert run(gleif.get("not-an-lei")) is None and seen == []
    assert run(gleif.get("vgrqxhf3j8vdlua7xe92"))["name"].startswith("INTERNATIONAL")


# ── The API ───────────────────────────────────────────────────────────────────


@pytest.fixture
def directory_written(Session):
    write(Session, records())


def search(q, **kw):
    return call("GET", "/api/v1/companies/search", params={"q": q}, **kw)


def test_search_returns_listed_then_registered_companies(
    directory_written, monkeypatch
):
    gleif_answers(
        monkeypatch,
        gleif_record(
            "VGRQXHF3J8VDLUA7XE92", "INTERNATIONAL BUSINESS MACHINES CORPORATION"
        ),
        gleif_record(
            "9LH5FXPWK61WWELUCY32", "INTERNATIONAL BUSINESS MACHINES SA", "ES"
        ),
    )
    body = search("International Business Machines").json()
    found = [(c["company_id"], c["kind"]) for c in body["companies"]]
    assert found[0] == ("wd:Q37156", "listed")
    # The US parent is the listed company already shown (same LEI): not repeated
    assert found[1:] == [("lei:9LH5FXPWK61WWELUCY32", "registered")]
    ibm = body["companies"][0]
    assert (ibm["ticker"], ibm["cik"], ibm["primary_listing"]["yahoo_symbol"]) == (
        "IBM",
        "0000051143",
        "IBM",
    )
    assert body["registered_search"] == "ok" and body["directory"]["ready"] is True


def test_search_still_works_when_gleif_is_down(directory_written):
    body = search("IBM").json()  # conftest makes GLEIF unreachable
    assert body["companies"][0]["company_id"] == "wd:Q37156"
    assert body["registered_search"] == "unavailable"


def test_short_queries_ask_nothing(directory_written, monkeypatch):
    seen = gleif_answers(monkeypatch)
    assert search("i").json()["companies"] == []
    search("ib")
    assert seen == []  # GLEIF only from 3 characters


def test_search_says_when_the_directory_is_missing(Session):
    body = search("IBM").json()
    assert body["directory"]["ready"] is False


def test_get_company(directory_written, monkeypatch):
    assert call("GET", "/api/v1/companies/wd:Q37156").json()["name"] == "IBM"
    assert call("GET", "/api/v1/companies/wd:Q404").status_code == 404
    assert call("GET", "/api/v1/companies/lei:VGRQXHF3J8VDLUA7XE92").status_code == 503
    gleif_answers(
        monkeypatch,
        gleif_record(
            "VGRQXHF3J8VDLUA7XE92", "INTERNATIONAL BUSINESS MACHINES CORPORATION"
        ),
    )
    assert (
        call("GET", "/api/v1/companies/lei:VGRQXHF3J8VDLUA7XE92").json()["kind"]
        == "registered"
    )


def test_every_org_sees_the_same_public_directory(directory_written):
    """Shared reference data: no org's rows, so another org's token sees the same answers."""
    mine = search("TCS").json()
    theirs = search("TCS", headers=bearer(org_id=OTHER_ORG)).json()
    assert mine == theirs
    assert (
        call(
            "GET", "/api/v1/companies/wd:Q37156", headers=bearer(org_id=OTHER_ORG)
        ).json()
        == call("GET", "/api/v1/companies/wd:Q37156").json()
    )


def test_companies_endpoints_need_sign_in(directory_written):
    assert search("IBM", signed_in=False).status_code == 401
    assert (
        call("GET", "/api/v1/companies/wd:Q37156", signed_in=False).status_code == 401
    )


def test_the_search_answer_is_json_serialisable_end_to_end(directory_written):
    assert json.loads(search("tcs").text)["companies"]


def test_facade_get_rejects_unknown_ids(Session):
    async def go():
        async with Session() as s:
            return await companies.get(s, "wd:Q37156")

    assert run(go()) is None


def test_control_characters_in_a_source_are_tolerated_and_cleaned(monkeypatch):
    monkeypatch.setattr(build, "MIN_WIKIDATA_COMPANIES", 1)
    monkeypatch.setattr(build, "MIN_SEC_COMPANIES", 1)
    raw = (
        '{"results": {"bindings": [{"item": {"value": "http://www.wikidata.org/entity/Q9"}, '
        '"ticker": {"value": "ZZ"}, "exchange": {"value": "http://www.wikidata.org/entity/Q13677"},'
        ' "label": {"value": "Tab\tCorp\x01"}}]}}'
    )

    def answer(request):
        if "wikidata" in str(request.url):
            if "altLabel" in request.content.decode():
                return httpx.Response(200, json={"results": {"bindings": []}})
            return httpx.Response(200, content=raw.encode())
        return httpx.Response(200, json=SEC)

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        found = {r.company_id: r for r in build.fetch(client)}
    assert found["wd:Q9"].name == "Tab Corp" and found["wd:Q9"].names == ["Tab Corp"]


def test_an_unexpected_shape_is_a_source_error(monkeypatch):
    monkeypatch.setattr(build, "MIN_WIKIDATA_COMPANIES", 1)
    monkeypatch.setattr(build, "MIN_SEC_COMPANIES", 1)
    with (
        httpx.Client(
            transport=sources_transport(aliases=[{"item": {"value": "x"}}])
        ) as client,
        pytest.raises(build.SourceError, match="unexpected"),
    ):
        build.fetch(client)


def test_temporary_errors_are_retried_then_given_up(monkeypatch):
    monkeypatch.setattr(build, "MIN_WIKIDATA_COMPANIES", 1)
    monkeypatch.setattr(build, "MIN_SEC_COMPANIES", 1)
    waits = []
    monkeypatch.setattr(build.time, "sleep", waits.append)
    calls = {"n": 0}
    inner = sources_transport()

    def flaky(request):
        if "wikidata" in str(request.url):
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(502)
        return inner.handle_request(request)

    with httpx.Client(transport=httpx.MockTransport(flaky)) as client:
        assert build.fetch(client)
    assert waits == list(build.RETRY_WAITS[:2])

    waits.clear()
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(503))
        ) as client,
        pytest.raises(build.SourceError, match="503"),
    ):
        build.fetch(client)
    assert waits == list(build.RETRY_WAITS)


def test_a_permanent_error_is_not_retried(monkeypatch):
    waits = []
    monkeypatch.setattr(build.time, "sleep", waits.append)
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(400))
        ) as client,
        pytest.raises(build.SourceError),
    ):
        build.fetch(client)
    assert waits == []
