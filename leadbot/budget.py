"""Per-site wall-clock budget (default 120 s), checked COOPERATIVELY between steps.

`check()` is called at the top of every loop that can take long (navigation, candidate loops, trigger tries,
the late-popup wait). When the budget is spent it raises SiteTimeout (a BaseException, so no `except Exception`
in a stage can swallow it); the pipeline then takes a screenshot and ends the run as TIMEOUT (or BLOCKED if a
block is known). The budget stops applying once the submit click has happened: from then on only the post-click
watchdog (leadbot.watchdog) is in charge, so a slow site can never cut verification short.
A call that is stuck inside Playwright never reaches a check(); the hard watchdog backs this module up.
"""
from __future__ import annotations

import time

DEFAULT_SECONDS = 120.0


class SiteTimeout(BaseException):
    def __init__(self, where: str = "") -> None:
        super().__init__(where)
        self.where = where


_deadline: float | None = None
_frozen = False


def start(seconds: float) -> None:
    global _deadline, _frozen
    _deadline, _frozen = time.time() + seconds, False


def stop() -> None:
    global _deadline, _frozen
    _deadline, _frozen = None, False


def freeze() -> None:
    """Call right before the submit click: the site budget no longer applies."""
    global _frozen
    _frozen = True


def remaining() -> float:
    return float("inf") if _deadline is None else _deadline - time.time()


def check(where: str = "") -> None:
    if _deadline is not None and not _frozen and time.time() > _deadline:
        raise SiteTimeout(where)
