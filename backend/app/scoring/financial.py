"""
Financial sub-scores, computed in Python (Phase 3, item 5; ADR 0048).

Four sub-scores of 0-25 each, from the ratios the collectors read, against
the industry's benchmark thresholds:

  liquidity          current ratio (quick ratio when it is missing)
  solvency           debt/equity (15 points) and interest coverage (10)
  profitability      net margin; negative EBITDA caps it at 5
  revenue_stability  revenue growth

The same inputs always give the same sub-scores, to the bit. The financial
agent sees them and may move each by at most MAX_ADJUSTMENT points, only
with a written justification (apply_adjustments); the LLM's own total is
not used. A sub-score with no data is NEUTRAL and costs confidence
instead: unknown is not the same as bad.

The thresholds are the numbers in knowledge_base.BENCHMARK_DOCS (the text
the agents read), as a table. An industry with none uses GENERAL, the IT
services figures, the strictest published profile.
"""

from __future__ import annotations

from dataclasses import dataclass

SUB_SCORES = ("liquidity", "solvency", "profitability", "revenue_stability")
MAX_POINTS = 25.0
NEUTRAL = 12.5
MAX_ADJUSTMENT = 10.0
# The figures the scoring prompt shows next to the computed sub-scores
PROMPT_FIELDS = (
    "industry",
    "current_ratio",
    "quick_ratio",
    "debt_equity_ratio",
    "interest_coverage",
    "net_margin",
    "gross_margin",
    "ebitda",
    "revenue_growth",
    "credit_rating",
    "years_in_operation",
    "company_size",
)
MIN_JUSTIFICATION = 20  # characters: "liquidity is fine" is not a reason

# Confidence by how many of the four sub-scores had data
# By sub-scores with data, as the prompt's confidence rules say: all four
# high, three medium, fewer than three low (under 0.5)
CONFIDENCE = {4: 0.95, 3: 0.8, 2: 0.45, 1: 0.3, 0: 0.2}
# ... and one level lower for negative EBITDA, D/E above 3x or revenue
# concentration above 50% (the prompt's "drop confidence one level")
RISKY_DEBT_EQUITY = 3.0
RISKY_CONCENTRATION = 50.0


@dataclass(frozen=True)
class Benchmark:
    name: str
    current_ratio_typical: float  # at or above: full liquidity points
    current_ratio_floor: float  # below: a red flag
    debt_equity_acceptable: float
    debt_equity_red: float
    interest_coverage_min: float
    net_margin_healthy: float  # percent
    growth_healthy: float  # percent, year over year


IT_SERVICES = Benchmark("IT Services", 1.8, 1.0, 1.5, 3.0, 5.0, 12.0, 8.0)
# The manufacturing text gives no acceptable D/E, only its red flag (4):
# half of it is taken as acceptable, as IT's 1.5 is half of its 3
MANUFACTURING = Benchmark("Manufacturing", 1.4, 1.0, 2.0, 4.0, 3.0, 7.0, 5.0)
GENERAL = Benchmark(
    "general (IT services thresholds)", *list(vars(IT_SERVICES).values())[1:]
)

_IT_WORDS = (
    "software",
    "it services",
    "information technology",
    "technology",
    "internet",
    "cloud",
    "saas",
    "cyber",
    "semiconductor",
    "computer",
)
_MANUFACTURING_WORDS = (
    "manufactur",
    "industrial",
    "automotive",
    "auto ",
    "aerospace",
    "chemical",
    "machinery",
    "hardware",
    "steel",
    "metal",
)


def benchmark_for(industry: str | None) -> Benchmark:
    text = (industry or "").lower()
    if any(w in text for w in _IT_WORDS):
        return IT_SERVICES
    if any(w in text for w in _MANUFACTURING_WORDS):
        return MANUFACTURING
    return GENERAL


def _number(data: dict, key: str) -> float | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _ramp(x: float, x0: float, x1: float, y0: float, y1: float) -> float:
    """y0 at x0 to y1 at x1, held at the ends."""
    if x1 == x0:
        return y1
    t = min(1.0, max(0.0, (x - x0) / (x1 - x0)))
    return y0 + t * (y1 - y0)


def liquidity(data: dict, b: Benchmark) -> float | None:
    ratio = _number(data, "current_ratio")
    if ratio is None:
        ratio = _number(data, "quick_ratio")
    if ratio is None:
        return None
    if ratio >= b.current_ratio_floor:
        return _ramp(ratio, b.current_ratio_floor, b.current_ratio_typical, 10, 25)
    return _ramp(ratio, 0.5, b.current_ratio_floor, 0, 10)


def solvency(data: dict, b: Benchmark) -> float | None:
    de = _number(data, "debt_equity_ratio")
    cover = _number(data, "interest_coverage")
    parts: list[tuple[float, float]] = []  # (points, out of)
    if de is not None:
        if de < 0:  # negative equity
            parts.append((0.0, 15.0))
        elif de <= b.debt_equity_acceptable:
            parts.append((15.0, 15.0))
        elif de <= b.debt_equity_red:
            parts.append(
                (_ramp(de, b.debt_equity_acceptable, b.debt_equity_red, 15, 5), 15.0)
            )
        else:
            parts.append(
                (_ramp(de, b.debt_equity_red, 2 * b.debt_equity_red, 5, 0), 15.0)
            )
    if cover is not None:
        if cover >= b.interest_coverage_min:
            parts.append((10.0, 10.0))
        elif cover >= 1:
            parts.append((_ramp(cover, 1, b.interest_coverage_min, 3, 10), 10.0))
        else:
            parts.append((_ramp(cover, 0, 1, 0, 3), 10.0))
    if not parts:
        return None
    return MAX_POINTS * sum(p for p, _ in parts) / sum(w for _, w in parts)


def profitability(data: dict, b: Benchmark) -> float | None:
    margin = _number(data, "net_margin")
    ebitda = _number(data, "ebitda")
    if margin is None:
        return None if ebitda is None else (5.0 if ebitda < 0 else NEUTRAL)
    if margin >= 0:
        points = _ramp(margin, 0, b.net_margin_healthy, 10, 25)
    else:
        points = _ramp(margin, -10, 0, 0, 10)
    if ebitda is not None and ebitda < 0:
        points = min(points, 5.0)
    return points


def revenue_stability(data: dict, b: Benchmark) -> float | None:
    growth = _number(data, "revenue_growth")
    if growth is None:
        return None
    if growth >= 0:
        return _ramp(growth, 0, b.growth_healthy, 12, 25)
    if growth >= -10:
        return _ramp(growth, -10, 0, 4, 12)
    return _ramp(growth, -30, -10, 0, 4)


@dataclass(frozen=True)
class Computed:
    benchmark: str
    sub_scores: dict[str, float | None]  # None: no data
    risky: bool = False  # a figure that drops confidence one level

    @property
    def available(self) -> int:
        return sum(v is not None for v in self.sub_scores.values())

    @property
    def confidence(self) -> float:
        level = max(0, self.available - 1) if self.risky else self.available
        return CONFIDENCE[level]

    def points(self, name: str) -> float:
        value = self.sub_scores[name]
        return NEUTRAL if value is None else value

    def as_prompt(self) -> dict:
        return {
            "benchmark": self.benchmark,
            **{
                k: ("DATA UNAVAILABLE (neutral 12.5)" if v is None else v)
                for k, v in self.sub_scores.items()
            },
        }


def compute(data: dict) -> Computed:
    b = benchmark_for(data.get("industry"))
    raw = {
        "liquidity": liquidity(data, b),
        "solvency": solvency(data, b),
        "profitability": profitability(data, b),
        "revenue_stability": revenue_stability(data, b),
    }
    ebitda, de = _number(data, "ebitda"), _number(data, "debt_equity_ratio")
    concentration = _number(data, "revenue_concentration")
    if concentration is None:
        concentration = _number(data, "top_customer_revenue_pct")
    risky = (
        (ebitda is not None and ebitda < 0)
        or (de is not None and de > RISKY_DEBT_EQUITY)
        or (concentration is not None and concentration > RISKY_CONCENTRATION)
    )
    return Computed(
        b.name, {k: None if v is None else round(v, 2) for k, v in raw.items()}, risky
    )


def red_flags(data: dict, b: Benchmark | None = None) -> list[str]:
    """The prompt's automatic red flags that follow from the numbers alone."""
    b = b or benchmark_for(data.get("industry"))
    flags = []
    ebitda, de = _number(data, "ebitda"), _number(data, "debt_equity_ratio")
    ratio, years = _number(data, "current_ratio"), _number(data, "years_in_operation")
    if ebitda is not None and ebitda < 0:
        flags.append("Negative EBITDA")
    if de is not None and de > b.debt_equity_red:
        flags.append(f"Debt/equity {de:g} is above {b.debt_equity_red:g}")
    if de is not None and de < 0:
        flags.append("Negative shareholder equity")
    if ratio is not None and ratio < b.current_ratio_floor:
        flags.append(f"Current ratio {ratio:g} is below {b.current_ratio_floor:g}")
    if years is not None and years < 2:
        flags.append("Less than 2 years in operation")
    return flags


def apply_adjustments(computed: Computed, adjustments: list[dict]) -> dict:
    """
    The final sub-scores and score: each computed sub-score moved by the
    LLM's adjustments, at most MAX_ADJUSTMENT in all, only with a written
    justification, and kept in 0-25. Returns the breakdown and the total.
    """
    moved: dict[str, float] = dict.fromkeys(SUB_SCORES, 0.0)
    reasons: dict[str, list[str]] = {k: [] for k in SUB_SCORES}
    refused: list[dict] = []
    for a in adjustments or []:
        name = a.get("sub_score")
        points = a.get("points")
        why = str(a.get("justification") or "").strip()
        if (
            name not in moved
            or isinstance(points, bool)
            or not isinstance(points, (int, float))
            or len(why) < MIN_JUSTIFICATION
        ):
            refused.append(a)
            continue
        moved[name] += float(points)
        reasons[name].append(why)
    breakdown = {}
    for name in SUB_SCORES:
        delta = max(-MAX_ADJUSTMENT, min(MAX_ADJUSTMENT, moved[name]))
        base = computed.points(name)
        final = max(0.0, min(MAX_POINTS, base + delta))
        breakdown[name] = {
            "computed": computed.sub_scores[name],
            "adjustment": round(final - base, 2),
            "justification": " ".join(reasons[name]),
            "final": round(final, 2),
        }
    return {
        "benchmark": computed.benchmark,
        "sub_scores": breakdown,
        "score": round(sum(float(v["final"] or 0) for v in breakdown.values()), 2),
        "refused_adjustments": refused,
    }


def shown(data: dict) -> dict:
    """The financial data as the agent is shown it: with the computed sub-scores."""
    return {**data, "computed_sub_scores": compute(data).as_prompt()}
