"""
The faithfulness judge (Phase 2, item 6; ADR 0033): does each agent say
only what its data says?

    make eval-judge RUN=tests/eval/runs/<time>   # judge every agent output in the runs
    make judge-sheet                             # 30 outputs for a person to label
    make judge-agreement                         # the judge against those labels

An agent's answer is checked against exactly the text it was shown: the
analysis request pipeline.agent_inputs and base_agent.analysis_prompt
rebuild from the run record (the same functions the agents use, so it is
byte for byte what the model was sent). Its reasoning, its explanation and
each red flag are split into statements, in code, so the judge and the
person who labels see the same numbered statements. The judge model gives
each one a verdict:

  supported     every fact in it is in the input or follows from it
  unsupported   it asserts something the input does not contain
  contradicted  the input says otherwise

and quotes the input. Code then checks the quote: a "supported" or
"contradicted" whose evidence is not in the input becomes "unsupported",
so the judge cannot vouch for a statement without pointing at the data.
A statement the judge does not answer is "unjudged", never supported.

The judge is not trusted until it is validated: 30 agent outputs labelled
by a person (judge-sheet), and judge-agreement reports how often the judge
agrees with them (Cohen's kappa, with an interval from resampling whole
outputs). Until then every faithfulness number says "judge not validated".
A validation holds for one judge only: this model, this prompt, this
statement splitting (METHOD); changing any of them needs a new one.

judge writes <run>/faithfulness/<case>.json next to each run record, each
agent's verdicts with the hash of the output and input they are for, so a
judgment that no longer matches its record is never counted.
"""

import argparse
import asyncio
import csv
import hashlib
import importlib.util
import json
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.base_agent import analysis_prompt
from app.llm.config import ReasoningEffort
from app.llm.response_cache import ResponseCacheMiss
from app.orchestrator.pipeline import AGENTS, Collected, agent_inputs
from app.prompts import load_prompt
from app.scoring import financial as financial_scoring


def _sibling(name: str) -> Any:
    """Another script in tests/eval, loaded by path: they are not a package."""
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(
        f"eval_{name}", EVAL_DIR / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


labelling = _sibling("labelling")

GOLDEN = EVAL_DIR / "golden_dataset.json"
LLM_CACHE = EVAL_DIR / "llm_cache"
OUT = EVAL_DIR / "faithfulness"
EXAMPLES = OUT / "examples.json"
SHEET = OUT / "sheet.md"
LABELS = OUT / "labels.csv"
VALIDATION = OUT / "validation.json"

# Not the agents' model (openai/gpt-oss-120b): a model grading its own
# answers is lenient with them, and it would take the agents' daily
# requests. qwen3.8-27b is refused more than 1,000 output tokens on this
# account: too few for 15 verdicts. No fallback: a metric is only
# comparable when one judge gave all of it (ADR 0033).
JUDGE_MODEL = "openai/gpt-oss-20b"
PROMPT = load_prompt("faithfulness_judge", 1)
# Statement splitting and the evidence check: part of what is validated
METHOD = 1
# Low reasoning effort, measured: at medium, 10 of 14 answers spent the
# whole budget on hidden reasoning and came back empty, and those that
# finished used 2,600 to 6,000 tokens. This account allows the judge model
# 8,000 tokens a minute (input and max_tokens together) and 200,000 a day:
# a medium answer cannot fit the minute beside a 3,000-token input. At low
# effort an answer takes 500 to 1,400 tokens, so 3,500 always leaves room,
# and a judgment costs about 3,500 tokens: some 55 a day. One effort, from
# the first call: a judge that answered some statements at one effort and
# the rest at another would not be one judge (the validation measures
# whether low is good enough).
REASONING_EFFORT: ReasoningEffort = "low"
OUTPUT_BUDGET = 3500
MAX_RATE_LIMIT_RETRIES = 3
# Everything that decides how the judge answers: a judgment or validation
# by any other judge does not count for this one
JUDGE = {
    "model": JUDGE_MODEL,
    "prompt": PROMPT.id,
    "prompt_sha256": PROMPT.sha256,
    "method": METHOD,
    "reasoning_effort": REASONING_EFFORT,
    "max_tokens": OUTPUT_BUDGET,
}

SUPPORTED, UNSUPPORTED, CONTRADICTED = "supported", "unsupported", "contradicted"
VERDICTS = (SUPPORTED, UNSUPPORTED, CONTRADICTED)
UNJUDGED = "unjudged"
FIELDS = ("reasoning", "explanation", "red_flags")
MIN_EVIDENCE_CHARS = 4

# Validation (judge-agreement)
SAMPLE_PER_AGENT = 6  # 6 x 5 agents = the plan's 30 examples
SEED = 20261227
MIN_KAPPA = 0.60  # Landis and Koch: "substantial" from 0.61
MIN_PROBLEM_RECALL = 0.80  # of the statements a person flags, the judge flags this many
MIN_PROBLEMS = 5  # fewer flagged statements cannot measure that recall
BOOTSTRAP_ROUNDS = 2000
LABEL_COLUMNS = ["example", "statement", "field", "text", "label", "note"]
# Who wrote the labels. Only a person's validate the judge: a model's
# labels measure how two models agree, which is worth knowing but is not
# the check the plan asks for (ADR 0033)
LABELLERS = ("person", "model")
EXIT_RETRY_LATER = 75


class FaithfulnessError(Exception):
    """Runs, sheets or labels that cannot be used, said in words the operator can act on."""


class JudgeUnreadable(Exception):
    """The judge's answer could not be read: its statements stay unjudged."""


class JudgeUnavailable(Exception):
    """The judge model is out of requests for now (exit 75: try again later)."""


# ─── Statements ───────────────────────────────────────────────────────────────

# A period after one of these does not end a sentence
ABBREVIATIONS = frozenset(
    [
        "e.g",
        "i.e",
        "vs",
        "inc",
        "corp",
        "ltd",
        "co",
        "no",
        "nos",
        "mr",
        "ms",
        "mrs",
        "dr",
        "st",
        "jr",
        "sr",
        "approx",
        "est",
        "fig",
        "al",
        "rs",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    ]
)
_BULLET = re.compile(r"^\s*(?:[-*•]\s+|\d{1,2}[.)]\s+|#{1,6}\s+)")
_OPEN, _CLOSE = "([{", ")]}"
_TRAILING = "\"'”’)]*"


def _clean(fragment: str) -> str:
    text = _BULLET.sub("", fragment)
    text = text.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", text).strip()


def _is_statement(text: str) -> bool:
    words = re.findall(r"[^\W_]+", text)
    if len(words) < 2:
        return False
    # A heading such as "Key signals:" is not a statement
    return not (text.endswith(":") and len(words) <= 5)


def split_sentences(text: str) -> list[str]:
    """
    Sentences, one statement each. Lines are split first (a bullet is its
    own statement); a period ends a sentence only outside brackets, before
    a space and an upper-case letter, digit or opening mark, and not after
    an abbreviation ("U.S.", "e.g.") or a single letter.
    """
    out: list[str] = []
    for line in text.splitlines():
        start, depth, i = 0, 0, 0
        while i < len(line):
            ch = line[i]
            if ch in _OPEN:
                depth += 1
            elif ch in _CLOSE:
                depth = max(0, depth - 1)
            elif ch in ".!?" and depth == 0:
                end = i + 1
                while end < len(line) and line[end] in _TRAILING:
                    end += 1
                rest = line[end:]
                nxt = rest.lstrip()
                if (
                    rest[:1].isspace()
                    and nxt
                    and (nxt[0].isupper() or nxt[0].isdigit() or nxt[0] in "\"'“[(*")
                ):
                    word = re.findall(r"[\w.]+$", line[start:i])
                    last = word[0].lower().rstrip(".") if word else ""
                    if ch != "." or not (
                        last in ABBREVIATIONS or len(last) == 1 or "." in last
                    ):
                        out.append(line[start:end])
                        start = end
                i = end - 1
            i += 1
        out.append(line[start:])
    return [s for s in (_clean(f) for f in out) if _is_statement(s)]


def statements(output: dict) -> list[dict]:
    """The numbered statements of one agent output a reader sees."""
    found: list[tuple[str, str]] = []
    for field in ("reasoning", "explanation"):
        value = output.get(field)
        if isinstance(value, str):
            found += [(field, s) for s in split_sentences(value)]
    for flag in output.get("red_flags") or []:
        if isinstance(flag, str) and _is_statement(_clean(flag)):
            found.append(("red_flags", _clean(flag)))
    return [{"n": i, "field": f, "text": t} for i, (f, t) in enumerate(found, 1)]


def _sha(value: Any) -> str:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, ensure_ascii=False)
    )
    return hashlib.sha256(text.encode()).hexdigest()


def output_sha(output: dict) -> str:
    return _sha({f: output.get(f) for f in FIELDS})


# ─── What each agent was shown ────────────────────────────────────────────────


def load_cases(path: Path = GOLDEN) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    default = data["_metadata"]["default_client_profile"]
    return {
        c["id"]: {**c, "client_profile": c.get("client_profile", default)}
        for c in data["cases"]
    }


def contexts(record: dict, case: dict) -> dict[str, str]:
    """Each agent's analysis request, rebuilt from the run record's collected input."""
    try:
        collected = Collected(**record["collected"])
    except (KeyError, TypeError) as e:
        raise FaithfulnessError(
            f"{record.get('case_id')}: the run record has no usable collected input ({e})"
        ) from e
    inputs = agent_inputs(collected, record["vendor_name"], case["client_profile"])
    return {
        name: analysis_prompt(
            f"{name}_data",
            record["vendor_name"],
            financial_scoring.shown(data) if name == "financial" else data,
        )
        for name, data in inputs.items()
    }


# ─── The model call ───────────────────────────────────────────────────────────


class Verdict(BaseModel):
    statement: int
    # A string, not an enum: Groq refuses the whole answer when one item
    # misses an enum, even in strict mode. Code checks the value.
    verdict: str
    evidence: str
    reason: str


class Judgement(BaseModel):
    verdicts: list[Verdict]


Ask = Callable[[str, list[dict]], Awaitable[list[Verdict]]]


def request_text(context: str, items: list[dict]) -> str:
    numbered = "\n".join(f"{s['n']}. {s['text']}" for s in items)
    return f"THE ANALYST'S INPUT\n<<<\n{context}\n>>>\n\nSTATEMENTS\n{numbered}"


async def ask_model(context: str, items: list[dict]) -> list[Verdict]:
    """The judge's verdicts, from the model (or the eval response cache when one is active)."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.agents.retry import is_daily_limit, is_rate_limit, rate_limit_wait
    from app.agents.structured_output import _failed_generation
    from app.llm.config import get_llm

    llm = get_llm(
        model_id=JUDGE_MODEL,
        max_tokens=OUTPUT_BUDGET,
        reasoning_effort=REASONING_EFFORT,
    )
    messages = [
        SystemMessage(content=PROMPT.text),
        HumanMessage(content=request_text(context, items)),
    ]
    waits = 0
    while True:
        structured = llm.with_structured_output(
            Judgement, method="json_schema", strict=True
        )
        try:
            answer = await structured.ainvoke(messages)
            judgement = (
                answer
                if isinstance(answer, Judgement)
                else Judgement.model_validate(answer)
            )
            return judgement.verdicts
        except Exception as e:  # sorted below: salvage, retry, wait, or re-raise
            partial = _failed_generation(e)
            salvaged = salvage(partial) if partial is not None else None
            if salvaged:
                return salvaged
            if partial is not None:
                # Unreadable, usually empty. Asking again is the same request
                # (the cache would give the same answer): its statements are
                # left unjudged, never guessed
                raise JudgeUnreadable("the judge's answer could not be read") from e
            wait = rate_limit_wait(e) if is_rate_limit(e) else None
            if wait is not None and is_daily_limit(e, wait):
                raise JudgeUnavailable(
                    f"{JUDGE_MODEL} has used its daily requests or tokens; what was "
                    "judged is kept (cached), so run the same command again later"
                ) from e
            if wait is None or waits == MAX_RATE_LIMIT_RETRIES:
                raise
            waits += 1
            await asyncio.sleep(wait + 1)


def salvage(partial: str) -> list[Verdict]:
    """The verdicts that fit the schema, from an answer Groq rejected because one did not."""
    try:
        items = json.loads(partial).get("verdicts")
    except (ValueError, AttributeError):
        return []
    kept = []
    for item in items if isinstance(items, list) else []:
        try:
            kept.append(Verdict.model_validate(item))
        except ValidationError:
            continue
    return kept


# ─── Checking the verdicts ────────────────────────────────────────────────────

_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")
_MARKS = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        " ": " ",
        " ": " ",
    }
)


def _plain(text: str) -> str:
    """For comparing quotes: JSON escapes read, quote marks and dashes made plain, case and spacing ignored."""
    text = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace("\\n", " ").replace('\\"', '"').translate(_MARKS)
    text = text.replace('"', "").replace("`", "")
    return re.sub(r"\s+", " ", text).strip().casefold()


def evidence_found(evidence: str, context: str) -> bool:
    """Every part of the quote ("..." joins parts) is in the input, word for word."""
    whole = _plain(context)
    parts = [p.strip(" .,;:'") for p in re.split(r"\.\.\.|…", _plain(evidence))]
    parts = [p for p in parts if p]
    if not parts or sum(len(p) for p in parts) < MIN_EVIDENCE_CHARS:
        return False
    return all(p in whole for p in parts)


def check(verdicts: list[Verdict], items: list[dict], context: str) -> list[dict]:
    """Each statement with its verdict, after the code's checks."""
    answered: dict[int, Verdict] = {}
    for v in verdicts:
        answered.setdefault(v.statement, v)  # the first answer for a number counts
    out = []
    for s in items:
        v = answered.get(s["n"])
        row = {
            **s,
            "verdict": UNJUDGED,
            "judge_said": None,
            "evidence": "",
            "reason": "",
            "check": None,
        }
        if v is None:
            row["check"] = "the judge gave no verdict"
        else:
            said = v.verdict.strip().lower()
            row.update(judge_said=said, evidence=v.evidence, reason=v.reason)
            if said not in VERDICTS:
                row["check"] = f"not a verdict: {v.verdict!r}"
            elif said in (SUPPORTED, CONTRADICTED) and not evidence_found(
                v.evidence, context
            ):
                row["verdict"] = UNSUPPORTED
                row["check"] = (
                    f"{said} by the judge, but its evidence is not in the input"
                )
            else:
                row["verdict"] = said
        out.append(row)
    return out


def summarise(rows: list[dict]) -> dict:
    counts = Counter(r["verdict"] for r in rows)
    judged = sum(counts[v] for v in VERDICTS)
    return {
        "counts": {v: counts[v] for v in (*VERDICTS, UNJUDGED)},
        # Share of judged statements that are supported; None when none were judged
        "score": round(counts[SUPPORTED] / judged, 4) if judged else None,
        # Every statement judged, and every one supported
        "faithful": bool(rows) and counts[SUPPORTED] == len(rows),
    }


async def verdicts_for(context: str, items: list[dict], ask: Ask) -> list[dict]:
    """The statements with their checked verdicts; all unjudged if the answer was unreadable."""
    if not items:
        return []
    try:
        answer = await ask(context, items)
    except JudgeUnreadable:
        rows = check([], items, context)
        for r in rows:
            r["check"] = "the judge's answer could not be read"
        return rows
    return check(answer, items, context)


async def judge_output(context: str, output: dict, ask: Ask) -> dict:
    rows = await verdicts_for(context, statements(output), ask)
    return {
        "context_sha256": _sha(context),
        "output_sha256": output_sha(output),
        "statements": rows,
        **summarise(rows),
    }


# ─── judge: every agent output in run folders ─────────────────────────────────


def load_records(
    folders: list[Path], skip_empty: bool = False
) -> list[tuple[Path, dict]]:
    found = []
    for folder in folders:
        paths = sorted(Path(folder).glob("case-*.json"))
        if not paths:
            if skip_empty:  # a replay that stopped before its first case
                continue
            raise FaithfulnessError(f"{folder}: no run records (case-*.json)")
        for path in paths:
            try:
                found.append((path, json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError) as e:
                raise FaithfulnessError(f"{path}: not readable ({e})") from e
    return found


def judgment_path(record_path: Path) -> Path:
    return record_path.parent / "faithfulness" / record_path.name


def fresh(judgment: dict | None, record: dict) -> bool:
    """judgment is by this judge, for exactly this record's agent outputs."""
    if not judgment or judgment.get("judge") != JUDGE:
        return False
    agents = judgment.get("agents") or {}
    for name in AGENTS:
        output = (record.get("agent_results") or {}).get(name)
        got = agents.get(name)
        if output is None:
            if got is not None:
                return False
        elif (
            not got or got.get("output_sha256") != output_sha(output) or "error" in got
        ):
            return False
    return True


def read_judgment(record_path: Path) -> dict | None:
    path = judgment_path(record_path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


async def judge_record(record: dict, case: dict, ask: Ask) -> dict:
    shown = contexts(record, case)
    agents: dict[str, Any] = {}
    for name in AGENTS:
        output = (record.get("agent_results") or {}).get(name)
        if output is None:
            agents[name] = None  # the agent failed: nothing to judge
            continue
        try:
            agents[name] = await judge_output(shown[name], output, ask)
        except JudgeUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 - recorded as this agent's "not judged", the rest go on
            agents[name] = {
                "output_sha256": output_sha(output),
                "error": f"{type(e).__name__}: {e}",
            }
    return {
        "case_id": record["case_id"],
        "vendor_name": record["vendor_name"],
        "judge": JUDGE,
        "agents": agents,
    }


def requests_needed(record: dict) -> int:
    return sum(
        1 for o in (record.get("agent_results") or {}).values() if o and statements(o)
    )


async def secure(requests: int, hold_id: str) -> Any:
    from app.llm import capacity
    from app.services import evaluation_capacity

    plan = await capacity.secure(
        [capacity.Need("faithfulness judge", (JUDGE_MODEL,), requests)], hold_id=hold_id
    )
    if not plan.ok:
        raise JudgeUnavailable(evaluation_capacity.refusal(plan))
    return plan.hold


async def judge_runs(folders: list[Path], cache_mode: str, force: bool = False) -> int:
    from app.llm import capacity
    from app.llm.response_cache import ResponseCache, caching

    cases = load_cases()
    cache = ResponseCache(LLM_CACHE, cache_mode)  # type: ignore[arg-type]
    failed = 0
    for path, record in load_records(folders):
        if record["case_id"] not in cases:
            raise FaithfulnessError(f"{path}: {record['case_id']} is not a golden case")
        if not force and fresh(read_judgment(path), record):
            print(f"{path.parent.name}/{path.name}: already judged")
            continue
        try:
            contexts(record, cases[record["case_id"]])
        except FaithfulnessError as e:
            print(f"error: {e}; not judged", file=sys.stderr)
            failed += 1
            continue
        need = requests_needed(record)
        hold = capacity.Hold(f"judge-{record['case_id']}", {})
        try:
            if cache_mode != "only" and need:
                hold = await secure(need, f"judge-{record['case_id']}")
            async with capacity.holding(hold):
                with caching(cache):
                    judgment = await judge_record(
                        record, cases[record["case_id"]], ask_model
                    )
        except JudgeUnavailable as e:
            print(f"stopped: {e}", file=sys.stderr)
            return EXIT_RETRY_LATER
        out = judgment_path(path)
        out.parent.mkdir(exist_ok=True)
        out.write_text(
            json.dumps(judgment, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        errors = [n for n, a in judgment["agents"].items() if a and "error" in a]
        failed += bool(errors)
        scores = {
            n: a.get("score")
            for n, a in judgment["agents"].items()
            if a and "error" not in a
        }
        line = f"{path.parent.name}/{path.name}: " + ", ".join(
            f"{n} {_pct(s)}" for n, s in scores.items()
        )
        print(
            line + (f"; not judged: {', '.join(errors)} (see {out})" if errors else "")
        )
    return 1 if failed else 0


def _pct(value: float | None) -> str:
    return "not measured" if value is None else f"{100 * value:.0f}%"


# ─── Run-level numbers (metrics.py) ───────────────────────────────────────────


def report(records: list[dict]) -> dict:
    """
    Faithfulness over run records (metrics.py passes the ones it scores).
    Only judgments by this judge, for exactly the record's outputs, count.
    """
    scores: list[float] = []
    by_agent: dict[str, list[float]] = defaultdict(list)
    counts: Counter[str] = Counter()
    outputs = faithful = with_contradiction = not_judged = 0
    for record in records:
        path = Path(record["_path"]) if "_path" in record else None
        judgment = read_judgment(path) if path else None
        current = fresh(judgment, record)
        for name in AGENTS:
            output = (record.get("agent_results") or {}).get(name)
            if output is None:
                continue
            got = (judgment or {}).get("agents", {}).get(name) if current else None
            if not got or got.get("score") is None:
                not_judged += 1
                continue
            outputs += 1
            scores.append(got["score"])
            by_agent[name].append(got["score"])
            counts.update(got["counts"])
            faithful += bool(got["faithful"])
            with_contradiction += bool(got["counts"].get(CONTRADICTED))
    mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None
    return {
        "judge": JUDGE,
        "validation": validation_status(),
        "outputs_judged": outputs,
        "outputs_not_judged": not_judged,
        "statements": {v: counts[v] for v in (*VERDICTS, UNJUDGED)},
        # Mean over outputs of the share of statements supported
        "score": mean(scores),
        "faithful_rate": round(faithful / outputs, 4) if outputs else None,
        "contradiction_rate": round(with_contradiction / outputs, 4)
        if outputs
        else None,
        "by_agent": {n: mean(by_agent[n]) for n in AGENTS},
    }


def validation_status(path: Path | None = None, examples: Path | None = None) -> dict:
    """Whether this judge has been validated against the human labels, and how well."""
    # Read at call time, not import time, so a test (or a caller) can point them elsewhere
    path, examples = path or VALIDATION, examples or EXAMPLES
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "validated": False,
            "summary": "not measured: no human labels yet (make judge-sheet, then make judge-agreement)",
        }
    if v.get("judge") != JUDGE:
        return {
            "validated": False,
            "summary": "not validated: the labels were compared with an earlier judge; run make judge-agreement again",
        }
    try:
        current = _sha(examples.read_text(encoding="utf-8"))
    except OSError:
        current = None
    if v.get("examples_sha256") != current:
        return {
            "validated": False,
            "summary": "not validated: the labelled examples have changed since; run make judge-agreement again",
        }
    a = v["agreement"]
    if v.get("labelled_by") != "person":
        who = v.get("labelled_by") or "unrecorded labeller"
        return {
            "validated": False,
            "summary": (
                f"not validated by people: the labels are a {who}'s "
                f"(agreement {a['observed']:.0%} with them on {v['statements']} statements)"
            ),
        }
    numbers = (
        f"kappa {a['kappa']:.2f} (95% interval {a['low']:.2f} to {a['high']:.2f}), "
        f"agreement {a['observed']:.0%} on {v['statements']} statements of {v['examples']} outputs"
        if a.get("kappa") is not None
        else f"agreement {a['observed']:.0%} (kappa undefined) on {v['statements']} statements"
    )
    if v.get("validated"):
        return {"validated": True, "summary": f"validated: {numbers}"}
    return {
        "validated": False,
        "summary": f"not validated ({'; '.join(v.get('reasons', []))}): {numbers}",
    }


# ─── sheet: outputs for a person to label ─────────────────────────────────────


def newest_records(found: list[tuple[Path, dict]]) -> dict[str, tuple[Path, dict]]:
    """The newest run of each case (the run time in the record, then the folder name)."""
    best: dict[str, tuple[Path, dict]] = {}
    for path, record in found:
        key = (record.get("run", {}).get("at", ""), str(path))
        old = best.get(record["case_id"])
        if old is None or key > (old[1].get("run", {}).get("at", ""), str(old[0])):
            best[record["case_id"]] = (path, record)
    return best


def sample(
    records: dict[str, tuple[Path, dict]],
    cases: dict[str, dict],
    per_agent: int = SAMPLE_PER_AGENT,
    seed: int = SEED,
) -> list[tuple[str, str]]:
    """
    (case, agent) pairs: per_agent outputs of each agent, from different
    cases, each agent's taken in turn from APPROVE, REVIEW and REJECT
    cases, preferring cases no other agent has used yet. Seeded: the same
    runs give the same sample.
    """
    rng = random.Random(seed)
    uses: Counter[str] = Counter()
    chosen: list[tuple[str, str]] = []
    for agent in AGENTS:
        pool = sorted(
            c
            for c, (_, r) in records.items()
            if (o := (r.get("agent_results") or {}).get(agent)) and statements(o)
        )
        if len(pool) < per_agent:
            raise FaithfulnessError(
                f"{agent}: {len(pool)} replayed case(s) have an output to label, {per_agent} are needed; "
                "replay more cases first (make eval-replay CASES=...)"
            )
        rng.shuffle(pool)
        pool.sort(key=lambda c: uses[c])  # stable: least used first, shuffled within
        groups: dict[str, list[str]] = defaultdict(list)
        for c in pool:
            groups[cases[c]["expected_recommendation"]].append(c)
        order = [g for g in labelling.DECISIONS if groups[g]]
        picked: list[str] = []
        while len(picked) < per_agent and any(groups[g] for g in order):
            for g in order:
                if groups[g] and len(picked) < per_agent:
                    picked.append(groups[g].pop(0))
        for c in picked:
            uses[c] += 1
            chosen.append((c, agent))
    return chosen


def build_examples(
    records: dict[str, tuple[Path, dict]],
    cases: dict[str, dict],
    chosen: list[tuple[str, str]],
) -> list[dict]:
    examples = []
    for case_id, agent in chosen:
        path, record = records[case_id]
        context = contexts(record, cases[case_id])[agent]
        output = record["agent_results"][agent]
        examples.append(
            {
                "id": f"{case_id}/{agent}",
                "case_id": case_id,
                "agent": agent,
                "vendor_name": record["vendor_name"],
                "run": f"{path.parent.name}/{path.name}",
                "context": context,
                "context_sha256": _sha(context),
                "output_sha256": output_sha(output),
                "statements": statements(output),
            }
        )
    return examples


GUIDE = """\
# Faithfulness labels: are the agents' statements backed by their data?

Each section below is one agent's answer about one vendor. First comes
**the input**: everything that agent was shown. Then its **statements**,
numbered. For each statement, decide from the input alone, and write one
word in the `label` column of `labels.csv` (same example and number):

- **supported**: every fact it asserts is in the input, or follows directly
  from it (arithmetic, rounding, 0.1822 = 18.22%, comparing a value with a
  threshold the input gives). "No credit rating is provided" is supported
  when the input has none. An opinion is supported when the facts it rests
  on are in the input and it follows reasonably from them.
- **contradicted**: the input says something different (another number,
  another status, a certification it shows as absent).
- **unsupported**: it asserts something the input does not contain (a fact,
  number, benchmark, requirement, date, event or certification), even if it
  is true in the real world.

Use only the input: what you know about the company does not count. A
statement with several facts is supported only if all are; if one is
contradicted, label it contradicted. Ignore which source is named in
brackets; judge the fact. Add a `note` when unsure. The AI judge's verdicts
are not shown here on purpose: label without them.
"""


def sheet_text(examples: list[dict]) -> str:
    parts = [GUIDE]
    for i, ex in enumerate(examples, 1):
        parts.append(
            f"\n---\n\n## {i}. `{ex['id']}`: {ex['vendor_name']}, {ex['agent']} agent\n"
        )
        parts.append(
            "### The input\n\n````text\n" + ex["context"].strip("\n") + "\n````\n"
        )
        parts.append("### Statements\n")
        parts += [
            f"{s['n']}. *({s['field'].replace('_', ' ')})* {s['text']}"
            for s in ex["statements"]
        ]
    return "\n".join(parts) + "\n"


def write_sheet(
    folders: list[Path], out: Path = OUT, force: bool = False
) -> list[dict]:
    if (
        (out / "labels.csv").exists()
        and not force
        and any(row.get("label") for row in _rows(out / "labels.csv"))
    ):
        raise FaithfulnessError(
            f"{out / 'labels.csv'} already has labels; pass --force to replace the examples and start again"
        )
    cases = load_cases()
    found = load_records(folders, skip_empty=True)
    unknown = sorted({r["case_id"] for _, r in found} - set(cases))
    if unknown:
        raise FaithfulnessError(f"not golden cases: {', '.join(unknown)}")
    usable, skipped = [], []
    for path, record in found:
        try:
            contexts(record, cases[record["case_id"]])
            usable.append((path, record))
        except FaithfulnessError:
            skipped.append(f"{path.parent.name}/{path.name}")
    if skipped:
        # Older run records lack part of the input (the vendor's identity,
        # before ADR 0024): what their agents read cannot be rebuilt
        print(
            f"skipped {len(skipped)} run record(s) whose input cannot be rebuilt: {', '.join(skipped)}"
        )
    records = newest_records(usable)
    examples = build_examples(records, cases, sample(records, cases))
    out.mkdir(parents=True, exist_ok=True)
    (out / "examples.json").write_text(
        json.dumps(
            {"judge_method": METHOD, "seed": SEED, "examples": examples},
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (out / "sheet.md").write_text(sheet_text(examples), encoding="utf-8")
    with (out / "labels.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LABEL_COLUMNS, lineterminator="\n")
        w.writeheader()
        for ex in examples:
            for s in ex["statements"]:
                w.writerow(
                    {
                        "example": ex["id"],
                        "statement": s["n"],
                        "field": s["field"],
                        "text": s["text"],
                        "label": "",
                        "note": "",
                    }
                )
    return examples


# ─── agreement: the judge against the labels ──────────────────────────────────


def _rows(path: Path) -> list[dict]:
    try:
        with path.open(newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))
    except OSError as e:
        raise FaithfulnessError(f"{path}: not readable ({e})") from e


def load_examples(path: Path = EXAMPLES) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise FaithfulnessError(
            f"{path}: no examples to compare ({e}); run make judge-sheet first"
        ) from e
    if data.get("judge_method") != METHOD:
        raise FaithfulnessError(
            f"{path} was split into statements by method {data.get('judge_method')}, "
            f"this judge uses {METHOD}: run make judge-sheet --force and label again"
        )
    return data["examples"]


def read_labels(path: Path, examples: list[dict]) -> dict[tuple[str, int], str | None]:
    """(example, statement) -> the person's label, None where not labelled yet."""
    texts = {(ex["id"], s["n"]): s["text"] for ex in examples for s in ex["statements"]}
    labels: dict[tuple[str, int], str | None] = {k: None for k in texts}
    seen: set[tuple[str, int]] = set()
    for line, row in enumerate(_rows(path), 2):
        try:
            key = (row["example"].strip(), int(row["statement"]))
        except (KeyError, ValueError, AttributeError) as e:
            raise FaithfulnessError(
                f"{path}:{line}: needs example and statement columns ({e})"
            ) from e
        if key not in texts:
            raise FaithfulnessError(
                f"{path}:{line}: {key[0]} #{key[1]} is not in {EXAMPLES.name}"
            )
        if key in seen:
            raise FaithfulnessError(f"{path}:{line}: {key[0]} #{key[1]} appears twice")
        seen.add(key)
        if (row.get("text") or "").strip() != texts[key]:
            raise FaithfulnessError(
                f"{path}:{line}: the statement text differs from {EXAMPLES.name}; was the sheet regenerated?"
            )
        label = (row.get("label") or "").strip().lower()
        if label and label not in VERDICTS:
            raise FaithfulnessError(
                f"{path}:{line}: label {row.get('label')!r} is not one of {', '.join(VERDICTS)}"
            )
        labels[key] = label or None
    return labels


def _binary(label: str) -> str:
    return "ok" if label == SUPPORTED else UNJUDGED if label == UNJUDGED else "problem"


BINARY = ("ok", "problem", UNJUDGED)


@dataclass
class Comparison:
    example: str
    statement: int
    human: str
    judge: str


def bootstrap_kappa(
    rows: list[Comparison], rounds: int = BOOTSTRAP_ROUNDS, seed: int = SEED
) -> tuple[float, float] | None:
    """
    A 95% interval for the statement-level kappa that resamples whole
    outputs: statements of one answer are not independent, so the usual
    standard error, which assumes they are, would be too narrow.
    """
    by_example: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in rows:
        by_example[r.example].append((_binary(r.human), _binary(r.judge)))
    groups = list(by_example.values())
    if len(groups) < 2:
        return None
    rng = random.Random(seed)
    kappas = []
    for _ in range(rounds):
        pairs = [p for _ in groups for p in rng.choice(groups)]
        k = labelling.cohen_kappa(pairs, BINARY).kappa
        if k is not None:
            kappas.append(k)
    if len(kappas) < rounds // 2:
        return None
    kappas.sort()
    return kappas[int(0.025 * len(kappas))], kappas[
        min(len(kappas) - 1, int(0.975 * len(kappas)))
    ]


def agreement(
    examples: list[dict],
    labels: dict[tuple[str, int], str | None],
    judged: dict[str, list[dict]],
    labelled_by: str = "person",
) -> dict:
    if labelled_by not in LABELLERS:
        raise FaithfulnessError(
            f"labelled_by is one of {', '.join(LABELLERS)}, not {labelled_by!r}"
        )
    rows = [
        Comparison(ex["id"], s["n"], labels[(ex["id"], s["n"])] or "", v["verdict"])
        for ex in examples
        for s, v in zip(ex["statements"], judged[ex["id"]], strict=True)
        if labels[(ex["id"], s["n"])]
    ]
    total = sum(len(ex["statements"]) for ex in examples)
    labelled_examples = {r.example for r in rows}
    complete = len(rows) == total
    if not rows:
        return {"complete": False, "labelled": 0, "statements_total": total}
    binary = labelling.cohen_kappa(
        [(_binary(r.human), _binary(r.judge)) for r in rows], BINARY
    )
    three = labelling.cohen_kappa(
        [(r.human, r.judge) for r in rows], (*VERDICTS, UNJUDGED)
    )
    interval = bootstrap_kappa(rows)
    problems = [r for r in rows if r.human != SUPPORTED]
    flagged = [r for r in rows if r.judge in (UNSUPPORTED, CONTRADICTED)]
    caught = sum(r.judge in (UNSUPPORTED, CONTRADICTED) for r in problems)
    right = sum(r.human != SUPPORTED for r in flagged)
    # Output level: is the whole answer faithful? (fully labelled outputs only)
    whole = []
    for ex in examples:
        if all(labels[(ex["id"], s["n"])] for s in ex["statements"]):
            human_ok = all(
                labels[(ex["id"], s["n"])] == SUPPORTED for s in ex["statements"]
            )
            judge_ok = all(v["verdict"] == SUPPORTED for v in judged[ex["id"]])
            whole.append(human_ok == judge_ok)
    per_label = {}
    for v in VERDICTS:
        both = sum(r.human == v and r.judge == v for r in rows)
        said, truth = sum(r.judge == v for r in rows), sum(r.human == v for r in rows)
        per_label[v] = {
            "labelled": truth,
            "judged": said,
            "agreed": both,
            "precision": round(both / said, 4) if said else None,
            "recall": round(both / truth, 4) if truth else None,
        }
    by_key = {
        (ex["id"], st["n"]): {**st, **v}
        for ex in examples
        for st, v in zip(ex["statements"], judged[ex["id"]], strict=True)
    }
    disagreements = []
    for r in rows:
        if r.human == r.judge:
            continue
        x = by_key[(r.example, r.statement)]
        disagreements.append(
            {
                "example": r.example,
                "statement": r.statement,
                "field": x.get("field"),
                "text": x.get("text", ""),
                "label": r.human,
                "judge": r.judge,
                "judge_said": x.get("judge_said"),
                "reason": x.get("reason", ""),
                "check": x.get("check"),
            }
        )
    result = {
        "labelled_by": labelled_by,
        "complete": complete,
        "labelled": len(rows),
        "statements_total": total,
        "examples": len(labelled_examples),
        "agreement": {
            "observed": round(binary.observed, 4),
            "expected": round(binary.expected, 4),
            "kappa": None if binary.kappa is None else round(binary.kappa, 4),
            "low": None if interval is None else round(interval[0], 4),
            "high": None if interval is None else round(interval[1], 4),
        },
        "three_way": {
            "observed": round(three.observed, 4),
            "kappa": None if three.kappa is None else round(three.kappa, 4),
            "matrix": {f"{h}|{j}": n for (h, j), n in sorted(three.matrix.items())},
        },
        "problems": {
            "flagged_by_person": len(problems),
            "caught_by_judge": caught,
            "recall": round(caught / len(problems), 4) if problems else None,
            "flagged_by_judge": len(flagged),
            "precision": round(right / len(flagged), 4) if flagged else None,
        },
        "outputs": {"compared": len(whole), "same_verdict": sum(whole)},
        "per_label": per_label,
        "disagreements": disagreements,
    }
    result["reasons"] = reasons(result, len(examples))
    result["validated"] = not result["reasons"]
    return result


def reasons(result: dict, examples_total: int) -> list[str]:
    """Why the judge is not validated yet; [] when it is."""
    out = []
    if result.get("labelled_by", "person") != "person":
        out.append(
            f"the labels are a {result['labelled_by']}'s, not a person's: they measure how "
            "two models agree, and only a person's labels validate the judge"
        )
    if not result["complete"]:
        out.append(
            f"{result['labelled']} of {result['statements_total']} statements labelled"
        )
    kappa = result["agreement"]["kappa"]
    if kappa is None:
        out.append("kappa undefined: every statement has the same label")
    elif kappa < MIN_KAPPA:
        out.append(f"kappa {kappa:.2f} is below {MIN_KAPPA:.2f}")
    p = result["problems"]
    if p["flagged_by_person"] < MIN_PROBLEMS:
        out.append(
            f"only {p['flagged_by_person']} statement(s) labelled unsupported or contradicted; "
            f"{MIN_PROBLEMS} are needed to measure how many the judge catches"
        )
    elif p["recall"] is not None and p["recall"] < MIN_PROBLEM_RECALL:
        out.append(
            f"the judge caught {p['recall']:.0%} of the flagged statements, {MIN_PROBLEM_RECALL:.0%} are needed"
        )
    if result.get("examples", 0) < examples_total:
        out.append(f"{result.get('examples', 0)} of {examples_total} outputs labelled")
    return out


def _cell(text: str, width: int) -> str:
    """Text for one Markdown table cell."""
    return " ".join(text.replace("|", "\\|").split())[:width]


def agreement_text(result: dict) -> str:
    who = result.get("labelled_by", "person")
    lines = [
        f"# Faithfulness judge against the labels ({'a person' if who == 'person' else 'a model'}'s)",
        "",
        f"Judge: {JUDGE_MODEL}, {PROMPT.id}, statement method {METHOD}.",
        "",
    ]
    if not result.get("labelled"):
        return (
            "\n".join(
                [
                    *lines,
                    f"**Not measured**: none of the {result['statements_total']} statements is labelled yet.",
                ]
            )
            + "\n"
        )
    a, p, o = result["agreement"], result["problems"], result["outputs"]
    kappa = (
        f"Cohen's kappa **{a['kappa']:.2f}**"
        + (
            f" (95% interval {a['low']:.2f} to {a['high']:.2f}, resampling whole outputs)"
            if a["low"] is not None
            else ""
        )
        + f": {labelling.strength(a['kappa'])} agreement"
        if a["kappa"] is not None
        else "Kappa undefined (one label for everything)"
    )
    lines += [
        f"**{result['labelled']} of {result['statements_total']} statements labelled**, in {result['examples']} outputs.",
        "",
        f"- Supported or not: the judge agrees on **{a['observed']:.0%}** of statements; chance alone would give {a['expected']:.0%}. {kappa}.",
        f"- Statements the labels flag: {p['flagged_by_person']}; the judge caught "
        + (
            f"**{p['recall']:.0%}**."
            if p["recall"] is not None
            else "not measured (none flagged)."
        ),
        f"- Statements the judge flagged: {p['flagged_by_judge']}; the labels agree on "
        + (
            f"{p['precision']:.0%}."
            if p["precision"] is not None
            else "not measured (none flagged)."
        ),
        f"- Whole outputs (faithful or not): same verdict on {o['same_verdict']} of {o['compared']}.",
        "",
        "Labels (rows) against judge (columns):",
        "",
        "| Label \\ judge | " + " | ".join((*VERDICTS, UNJUDGED)) + " |",
        "|---|" + "---|" * (len(VERDICTS) + 1),
    ]
    m = result["three_way"]["matrix"]
    for h in VERDICTS:
        lines.append(
            f"| {h} | "
            + " | ".join(str(m.get(f"{h}|{j}", 0)) for j in (*VERDICTS, UNJUDGED))
            + " |"
        )
    lines += [
        "",
        (
            "Per label (precision: of the judge's verdicts with this label, the share "
            "the labels agree with; recall: of the statements labelled so, the share "
            "the judge gave the same verdict):"
        ),
        "",
        "| Label | Labelled | Judge said | Agreed | Precision | Recall |",
        "|---|---|---|---|---|---|",
    ]
    for v, n in result["per_label"].items():
        lines.append(
            f"| {v} | {n['labelled']} | {n['judged']} | {n['agreed']} | "
            f"{_pct(n['precision'])} | {_pct(n['recall'])} |"
        )
    d = result["disagreements"]
    lines += ["", f"Disagreements ({len(d)}):", ""]
    if d:
        lines += [
            "| Statement | Label | Judge | Text | Judge's reason |",
            "|---|---|---|---|---|",
        ]
        for x in d:
            judge = x["judge"] + (
                f" (said {x['judge_said']})"
                if x["judge_said"] and x["judge_said"] != x["judge"]
                else ""
            )
            lines.append(
                f"| {x['example']} #{x['statement']} | {x['label']} | {judge} | "
                f"{_cell(x['text'], 150)} | {_cell(x['check'] or x['reason'], 150)} |"
            )
    lines.append("")
    lines += (
        ["**Validated**: the judge's faithfulness numbers can be trusted."]
        if result["validated"]
        else [f"**Not validated**: {'; '.join(result['reasons'])}."]
    )
    return "\n".join(lines) + "\n"


async def judge_examples(
    examples: list[dict], cache_mode: str, ask: Ask = ask_model
) -> dict[str, list[dict]]:
    from app.llm import capacity
    from app.llm.response_cache import ResponseCache, caching

    hold = capacity.Hold("judge-agreement", {})
    if cache_mode != "only" and ask is ask_model:
        hold = await secure(len(examples), "judge-agreement")
    out = {}
    async with capacity.holding(hold):
        with caching(ResponseCache(LLM_CACHE, cache_mode)):  # type: ignore[arg-type]
            for ex in examples:
                out[ex["id"]] = await verdicts_for(ex["context"], ex["statements"], ask)
    return out


def write_validation(
    result: dict,
    labels_path: Path,
    examples_path: Path = EXAMPLES,
    path: Path = VALIDATION,
) -> None:
    path.write_text(
        json.dumps(
            {
                "judge": JUDGE,
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "examples_sha256": _sha(examples_path.read_text(encoding="utf-8")),
                "labels_sha256": _sha(labels_path.read_text(encoding="utf-8")),
                "labelled_by": result["labelled_by"],
                "examples": result["examples"],
                "statements": result["labelled"],
                "thresholds": {
                    "kappa": MIN_KAPPA,
                    "problem_recall": MIN_PROBLEM_RECALL,
                    "min_problems": MIN_PROBLEMS,
                },
                **{
                    k: result[k]
                    for k in (
                        "agreement",
                        "three_way",
                        "problems",
                        "outputs",
                        "per_label",
                        "disagreements",
                        "validated",
                        "reasons",
                    )
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("judge", help="judge every agent output in run folders")
    p.add_argument("runs", nargs="+", type=Path)
    p.add_argument("--cache", choices=("use", "only", "refresh"), default="use")
    p.add_argument(
        "--force", action="store_true", help="judge again even when already judged"
    )
    p = sub.add_parser(
        "sheet", help=f"{SAMPLE_PER_AGENT * len(AGENTS)} outputs for a person to label"
    )
    p.add_argument("runs", nargs="+", type=Path)
    p.add_argument(
        "--force", action="store_true", help="replace examples that already have labels"
    )
    p = sub.add_parser("agreement", help="the judge against the labels")
    p.add_argument("sheet", nargs="?", type=Path, default=LABELS)
    p.add_argument("--cache", choices=("use", "only", "refresh"), default="use")
    p.add_argument(
        "--labelled-by",
        choices=LABELLERS,
        required=True,
        help="who wrote the labels: only a person's validate the judge",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "judge":
            return asyncio.run(judge_runs(args.runs, args.cache, args.force))
        if args.command == "sheet":
            examples = write_sheet(args.runs, force=args.force)
            n = sum(len(e["statements"]) for e in examples)
            print(
                f"{len(examples)} outputs, {n} statements -> {SHEET} (read) and {LABELS} (label)"
            )
            return 0
        examples = load_examples()
        labels = read_labels(args.sheet, examples)
        if not any(labels.values()):
            print(
                agreement_text({"labelled": 0, "statements_total": len(labels)}), end=""
            )
            return 0
        try:
            judged = asyncio.run(judge_examples(examples, args.cache))
        except JudgeUnavailable as e:
            print(f"stopped: {e}", file=sys.stderr)
            return EXIT_RETRY_LATER
        except ResponseCacheMiss as e:
            raise FaithfulnessError(
                f"{e} (the judge has not seen these examples yet)"
            ) from e
        result = agreement(examples, labels, judged, args.labelled_by)
        print(agreement_text(result), end="")
        if result["complete"]:
            write_validation(result, args.sheet)
            print(f"wrote {VALIDATION}")
        return 0
    except FaithfulnessError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
