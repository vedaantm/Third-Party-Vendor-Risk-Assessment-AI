# backend/app/workflows/steps.py

"""
The order of an evaluation's steps (ADR 0049), written once for both
engines:

  - the Temporal workflow (workflow.py), where call() runs an activity on
    a worker and a crash resumes after the last finished step;
  - the inline runner (activities.run_inline), where call() runs the same
    activity function in this process.

This module is imported inside the workflow sandbox, so it does nothing
but order the calls: no I/O, no clock, no randomness, no app imports.

    acquire_slot                            (one of the org's places in its lane)
    resolve_entity
    ├── fetch_financials ── ofac_screen     (sanctions need the industry)
    └── discover_certs                      (side by side with the above)
    prepare_context                         (injection screen, RAG context)
    run_agent × 5                           (side by side)
    meta_decide
    persist
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

AGENTS = ("financial", "compliance", "operational", "reputation", "strategic")

Call = Callable[..., Awaitable[Any]]  # call(activity name, *args)
Report = Callable[[str, int], Awaitable[None]]  # report(step text, percent)
Describe = Callable[[Exception], str]  # a failure, in words a user can act on


async def together(*steps: Awaitable[Any]) -> list[Any]:
    """
    The steps' results, run side by side. The first failure is raised as
    itself and the other steps are cancelled.
    """
    tasks = [asyncio.ensure_future(s) for s in steps]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def evaluate(call: Call, report: Report, inp: dict) -> dict:
    """The evaluation's steps; returns the response the job stores."""
    if "lane" in inp:
        # A workflow started before lanes has no lane and never took a
        # place: its recorded history has no such step to replay
        await call("acquire_slot", inp)
    await report("Starting evaluation", 2)
    inp = {**inp, "vendor": await call("resolve_entity", inp)}

    await report("Collecting financial data, sanctions and certifications", 5)

    async def financials_then_sanctions() -> tuple[dict, dict]:
        financial_data = await call("fetch_financials", inp)
        compliance_data = await call("ofac_screen", inp, financial_data)
        return financial_data, compliance_data

    (financial_data, compliance_data), certifications = await together(
        financials_then_sanctions(), call("discover_certs", inp)
    )

    await report("Screening outside text and retrieving context", 24)
    prepared = await call(
        "prepare_context", inp, financial_data, compliance_data, certifications
    )

    await report("Running the five analysis agents", 40)
    outputs = await together(
        *(call("run_agent", inp, name, prepared["state"]) for name in AGENTS)
    )

    await report("Synthesising recommendation (meta-agent)", 92)
    decided = await call(
        "meta_decide", inp, prepared, dict(zip(AGENTS, outputs, strict=True))
    )

    await report("Saving evaluation results", 96)
    await call("persist", inp, prepared, decided)
    await report("Done", 100)
    return decided["response"]


async def run(call: Call, report: Report, describe: Describe, inp: dict) -> dict:
    """evaluate(), and on any failure the job marked failed (and the hold released)."""
    try:
        return await evaluate(call, report, inp)
    except BaseException as e:
        message = (
            describe(e) if isinstance(e, Exception) else "The evaluation was cancelled."
        )
        await call("mark_failed", inp, message)
        raise
