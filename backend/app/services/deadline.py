"""
A deadline for blocking library calls that take no timeout of their own,
such as yfinance's Ticker.info (ADR 0048). The call runs in a worker
thread; past the deadline the caller gets DeadlineExceeded and moves on.
Python cannot kill the thread, so it finishes in the background and its
answer is dropped; the pool is shared, so a hung call holds one worker, not
the request.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import TypeVar

T = TypeVar("T")

_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="deadline")


class DeadlineExceeded(TimeoutError):
    pass


def call_with_deadline(fn: Callable[[], T], seconds: float | None = None) -> T:
    if seconds is None:
        from app.settings import settings

        seconds = settings.external_call_timeout
    future = _POOL.submit(fn)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout:
        future.cancel()
        raise DeadlineExceeded(f"no answer within {seconds:g}s") from None
