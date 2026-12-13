"""search_web: results whose link has no usable href get an empty URL."""

import functools
import json

from bs4 import BeautifulSoup

from app.services import cert_discovery_agent as agent


class _Response:
    def __init__(self, text: str):
        self.text = text


def _search(monkeypatch, html: str) -> list[dict]:
    monkeypatch.setattr(agent.requests, "post", lambda *a, **k: _Response(html))
    return json.loads(agent.search_web.invoke({"query": "acme soc 2"}))


def test_result_link_without_href_gets_an_empty_url(monkeypatch):
    html = (
        '<div class="result"><a class="result__a">Acme SOC 2</a>'
        '<a class="result__snippet">Report</a></div>'
    )
    assert _search(monkeypatch, html) == [
        {"title": "Acme SOC 2", "url": "", "snippet": "Report"}
    ]


def test_result_link_with_a_list_href_gets_an_empty_url(monkeypatch):
    # With href declared multi-valued, BeautifulSoup returns it as a list
    # (AttributeValueList), the case its type hints now allow for.
    soup = functools.partial(
        BeautifulSoup, multi_valued_attributes={"*": ["class"], "a": ["href"]}
    )
    monkeypatch.setattr(agent, "BeautifulSoup", soup)
    html = '<div class="result"><a class="result__a" href="/a /b">Acme</a></div>'
    assert _search(monkeypatch, html) == [{"title": "Acme", "url": "", "snippet": ""}]
