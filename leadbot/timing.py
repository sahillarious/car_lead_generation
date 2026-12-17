"""Per-run timing of sub-steps (navigation, settle waits, consent/overlay handling, screenshots, form scans...).

`with timed("navigate.goto"): ...` adds the elapsed wall time to that name. pipeline.run() resets it per site and
writes snapshot() into result.json under "timings", next to the per-stage seconds, so a slow site shows WHERE the
time went. Plain module state: one site runs per process."""
from __future__ import annotations

import functools
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

_T: dict[str, list[float]] = {}  # name -> [total seconds, count]


def reset() -> None:
    _T.clear()


def add(name: str, seconds: float) -> None:
    rec = _T.setdefault(name, [0.0, 0])
    rec[0] += seconds
    rec[1] += 1


@contextmanager
def timed(name: str) -> Iterator[None]:
    t0 = time.perf_counter()
    try:
        yield
    finally:
        add(name, time.perf_counter() - t0)


def timed_fn(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator form of timed() for plain functions (never for context managers or generators)."""
    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(*a: Any, **kw: Any) -> Any:
            with timed(name):
                return fn(*a, **kw)
        return wrapper
    return deco


def snapshot() -> dict[str, dict[str, float]]:
    """{name: {"s": total seconds, "n": calls}}, slowest first."""
    return {k: {"s": round(v[0], 2), "n": int(v[1])} for k, v in sorted(_T.items(), key=lambda kv: -kv[1][0])}
