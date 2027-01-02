"""
Check the model's citations against the document text.

For every cited value, the quote must be at least MIN_QUOTE_CHARS long and
appear (whitespace and case aside) on the page given. If it's on a different
page, the page is corrected; if it's nowhere, the citation is marked
unverified.

A quote that is really in the document isn't enough for the facts the
evidence tier depends on: the model could quote the right sentence and still
return a different value (a misreading, or a document that talked it into
one). So for those fields (VALUE_CHECKS) the value is also read back out of
the quote, in code, and the citation is verified only when the two agree:

- dates: the quote must contain the date. An end date (period_end,
  expiry_date, a bridge letter's covers_through) must be the latest date in
  the quote, a start date the earliest, so "October 1, 2023 to September 30,
  2024" can't be cited for a period ending October 1.
- report_type: the quote must say Type 1 / Type I (or Type 2 / Type II), and
  not the other one.
- opinion: the quote must carry that opinion's wording. "unqualified" also
  needs a document with no qualified, adverse or disclaimed opinion anywhere
  in it.

A quote the model shortened with an ellipsis ("In our opinion, ... operated
effectively throughout the period ...") is not verbatim, but each piece may
be. It counts only if every piece is on one page, in order, with at most
MAX_ELIDED_GAP characters left out between two, and then the stored quote
becomes the full text of the page from the first piece to the last
(`model_quote` keeps what the model wrote). Every later check reads that
full text, so whatever the ellipsis hid ("except for ...") is seen.

The model can misread a page number; it can't invent a quote that survives
this check, nor attach a value the quote doesn't state. What the check can't
catch is a document that states something false about itself: the facts are
the document's own claims.
"""

import re
from collections.abc import Callable
from datetime import date
from typing import Any

MAX_QUOTE_CHARS = 300
# Shorter quotes ("2", "Type 2") match almost any report by chance
MIN_QUOTE_CHARS = 12

# Why a citation is unverified, stored with it for the client
QUOTE_MISSING = "quote_missing"
QUOTE_TOO_SHORT = "quote_too_short"
QUOTE_NOT_FOUND = "quote_not_found"
VALUE_NOT_IN_QUOTE = "value_not_in_quote"
QUOTE_OFF_TOPIC = "quote_off_topic"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _locate(quote: str, page: int | None, pages: list[str]) -> int | None:
    """The 1-based page the quote is on, preferring the cited one."""
    needle = _norm(quote)
    if not needle:
        return None
    normed = [_norm(p) for p in pages]
    if page is not None and 1 <= page <= len(pages) and needle in normed[page - 1]:
        return page
    for number, text in enumerate(normed, start=1):
        if needle in text:
            return number
    return None


ELLIPSIS = re.compile(r"\s*(?:\.\s?\.\s?\.|\u2026)\s*")
MAX_ELIDED_GAP = 200  # characters one ellipsis may stand for
MAX_ELIDED_PIECES = 6
MIN_PIECE_CHARS = 4


def _expand_elided(quote: str, page: int | None, pages: list[str]) -> str | None:
    """The page's own text an elided quote stands for, or None (see the docstring)."""
    pieces = [p.strip() for p in ELLIPSIS.split(quote) if p.strip(" ,;:.")]
    if len(pieces) < 2 or len(pieces) > MAX_ELIDED_PIECES:
        return None
    if any(len(_norm(p)) < MIN_PIECE_CHARS for p in pieces):
        return None
    if len(_norm("".join(pieces))) < MIN_QUOTE_CHARS:
        return None
    words = [r"\s+".join(re.escape(w) for w in piece.split()) for piece in pieces]
    pattern = re.compile(rf"[\s\S]{{0,{MAX_ELIDED_GAP}}}?".join(words), re.IGNORECASE)
    order = list(range(1, len(pages) + 1))
    if page is not None and 1 <= page <= len(pages):
        order.remove(page)
        order.insert(0, page)
    for number in order:
        found = pattern.search(pages[number - 1])
        if found:
            return re.sub(r"\s+", " ", found.group(0)).strip()
    return None


def _unverified(out: dict[str, Any], reason: str) -> dict[str, Any]:
    out["verified"] = False
    out["unverified_reason"] = reason
    return out


def verify_citation(cited: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    """Return the citation with a checked page and a `verified` flag."""
    out = dict(cited)
    out.pop("unverified_reason", None)
    quote = out.get("quote")
    if isinstance(quote, str):
        quote = quote.strip()
        page_hint = out.get("page") if isinstance(out.get("page"), int) else None
        expanded = (
            _expand_elided(quote, page_hint, pages) if ELLIPSIS.search(quote) else None
        )
        if expanded is not None:
            out["model_quote"] = quote[:MAX_QUOTE_CHARS]
            quote = expanded[: 2 * MAX_QUOTE_CHARS]
        else:
            quote = quote[:MAX_QUOTE_CHARS]
        out["quote"] = quote or None
    page = out.get("page") if isinstance(out.get("page"), int) else None
    if not isinstance(quote, str) or not quote:
        return _unverified(out, QUOTE_MISSING)
    if len(_norm(quote)) < MIN_QUOTE_CHARS:
        return _unverified(out, QUOTE_TOO_SHORT)
    found = _locate(quote, page, pages)
    if found is None:
        if page is not None and not 1 <= page <= len(pages):
            out["page"] = None  # a page the document doesn't have
        return _unverified(out, QUOTE_NOT_FOUND)
    out["page"] = found
    out["verified"] = True
    return out


# ── Reading values back out of quotes ─────────────────────────────────────

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}  # fmt: skip
_MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DAY_YEAR = re.compile(rf"\b{_MONTH}\s+{_DAY},?\s+(\d{{4}})\b")
_DAY_MONTH_YEAR = re.compile(rf"\b{_DAY}\s+(?:of\s+)?{_MONTH},?\s+(\d{{4}})\b")


def _date(year: str, month: int, day: str) -> date | None:
    try:
        return date(int(year), month, int(day))
    except ValueError:
        return None


def dates_in(text: str) -> list[date]:
    """
    Every date written as 2024-09-30, September 30, 2024 or 30 September
    2024 (month names may be abbreviated). All-numeric forms like 09/10/2024
    are ambiguous between day-first and month-first, so they don't count.
    """
    text = _norm(text)
    found = [_date(y, int(m), d) for y, m, d in _ISO_DATE.findall(text)]
    found += [_date(y, _MONTHS[m[:3]], d) for m, d, y in _MONTH_DAY_YEAR.findall(text)]
    found += [_date(y, _MONTHS[m[:3]], d) for d, m, y in _DAY_MONTH_YEAR.findall(text)]
    return [d for d in found if d is not None]


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _date_check(pick: Callable[[list[date]], date]) -> Callable[..., bool]:
    def check(value: Any, quote: str, pages: list[str], sentence: str) -> bool:
        wanted, written = _as_date(value), dates_in(quote)
        return wanted is not None and bool(written) and pick(written) == wanted

    return check


_TYPE_1 = re.compile(r"\btype\s*(?:1|i)\b")
_TYPE_2 = re.compile(r"\btype\s*(?:2|ii)\b")


# "This is not a Type 2 report" names a type without being that type
_NEGATION = re.compile(r"\b(?:not|no|never|neither|nor|without)\b|n't\b")


def _report_type_check(value: Any, quote: str, pages: list[str], sentence: str) -> bool:
    text = _norm(quote)
    if _NEGATION.search(text):
        return False
    one, two = bool(_TYPE_1.search(text)), bool(_TYPE_2.search(text))
    if value == 1:
        return one and not two
    if value == 2:
        return two and not one
    return False


# Wording that marks each modified opinion. \bqualified does not match
# "unqualified" (no word boundary inside it).
_QUALIFIED = re.compile(r"\bexcept for\b|\bqualified\b")
_ADVERSE = re.compile(r"\badverse\b|\bdo(?:es)? not present fairly\b")
_DISCLAIMER = re.compile(r"\bdo(?:es)? not express\b|\bdisclaim")
_UNQUALIFIED = re.compile(r"\bin our opinion\b|\bunqualified\b")
# A modified opinion anywhere in the report rules out "unqualified". These
# are section headings and set phrases; a bare "except for" is too common in
# control descriptions to count across the whole document.
_MODIFIED_ANYWHERE = re.compile(
    r"\b(?:basis for )?(?:qualified|adverse) opinion\b"
    r"|\bdisclaimer of opinion\b|\bdo(?:es)? not express an opinion\b"
)


def _opinion_check(value: Any, quote: str, pages: list[str], sentence: str) -> bool:
    text = _norm(quote)
    qualified = bool(_QUALIFIED.search(text))
    adverse = bool(_ADVERSE.search(text))
    disclaimer = bool(_DISCLAIMER.search(text))
    if value == "unqualified":
        document = _norm("\n".join(pages))
        # The whole sentence, not just the quoted part: "In our opinion, ...,
        # except for ..." can be quoted without its "except for"
        modified_sentence = any(
            p.search(sentence) for p in (_QUALIFIED, _ADVERSE, _DISCLAIMER)
        )
        return (
            bool(_UNQUALIFIED.search(text))
            and not (qualified or adverse or disclaimer or modified_sentence)
            and not _MODIFIED_ANYWHERE.search(document)
        )
    if value == "qualified":
        return qualified
    if value == "adverse":
        return adverse
    if value == "disclaimer":
        return disclaimer
    return False


_end_date = _date_check(max)
_start_date = _date_check(min)

# field -> (the key holding its value, the check)
VALUE_CHECKS: dict[str, tuple[str, Callable[..., bool]]] = {
    "report_type": ("value", _report_type_check),
    "opinion": ("value", _opinion_check),
    "period_start": ("value", _start_date),
    "period_end": ("value", _end_date),
    "issue_date": ("value", _start_date),
    "expiry_date": ("value", _end_date),
    "bridge_letter": ("covers_through", _end_date),
}


# A date quote must be about that date: "Date of this report: November 1,
# 2026" holds a real date, but not the end of the audit period. issue_date
# has no topic check because it can only add reasons, never earn a tier.
TOPIC_WORDS: dict[str, re.Pattern[str]] = {
    "period_start": re.compile(r"\bperiod\b|\bas of\b|\bthroughout\b|\bfrom\b"),
    "period_end": re.compile(r"\bperiod\b|\bas of\b|\bthrough(?:out)?\b|\bending\b"),
    "expiry_date": re.compile(r"\bexpir|\bvalid (?:until|to|through)\b|\bvalidity\b"),
    "bridge_letter": re.compile(
        r"\bbridge\b|\bthrough\b|\buntil\b|\bup to\b|\bcover|\bno material change"
    ),
}


def _sentence_around(quote: str, page_text: str) -> str:
    """The sentence(s) of the page that contain the quote, normalised."""
    text, needle = _norm(page_text), _norm(quote)
    at = text.find(needle)
    if at < 0:
        return needle
    start = text.rfind(". ", 0, at)
    end = text.find(". ", at + len(needle))
    return text[0 if start < 0 else start + 2 : len(text) if end < 0 else end + 1]


def verify_field(name: str, cited: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    """verify_citation, plus the value check when `name` has one."""
    out = verify_citation(cited, pages)
    check = VALUE_CHECKS.get(name)
    if out["verified"] and check is not None:
        value_key, agrees = check
        value = out.get(value_key)
        if value is None:
            return out
        sentence = _sentence_around(out["quote"], pages[out["page"] - 1])
        if not agrees(value, out["quote"], pages, sentence):
            return _unverified(out, VALUE_NOT_IN_QUOTE)
        topic = TOPIC_WORDS.get(name)
        if topic is not None and not topic.search(_norm(out["quote"])):
            return _unverified(out, QUOTE_OFF_TOPIC)
    return out


def _is_citation(value: Any) -> bool:
    return isinstance(value, dict) and "page" in value and "quote" in value


def verify_all(extracted: dict[str, Any], pages: list[str]) -> dict[str, Any]:
    """Verify every citation in a dumped Soc2Report / Iso27001Certificate."""
    out: dict[str, Any] = {}
    for key, value in extracted.items():
        if _is_citation(value):
            out[key] = verify_field(key, value, pages)
        elif isinstance(value, list) and all(_is_citation(v) for v in value):
            out[key] = [verify_citation(v, pages) for v in value]
        else:
            out[key] = value
    return out
