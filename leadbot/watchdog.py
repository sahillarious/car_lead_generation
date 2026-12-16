"""Hard wall-clock deadlines that fire even when the main thread is stuck inside a Playwright call.

Playwright's sync API cannot be called from another thread, and a blocked call (a response body that never
finishes, an evaluate() on a frame that is mid-navigation) cannot be interrupted. So this thread touches NO browser
object: its handlers work from plain Python state (what the network recorder and the last poll collected), write
the verdict, result.json and ledger outcome to disk, flush the logs, and then end the process with os._exit.

Named deadlines: arm("site", ...) bounds the whole pre-click run, arm("post_click", ...) the verification window,
and guard(...) bounds one individual call. The earliest deadline that expires fires its own handler once.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator


class Watchdog:
    def __init__(self, exit_fn: Callable[[int], None] | None = None, tick: float = 0.1) -> None:
        self._exit = exit_fn or self._hard_exit
        self._deadlines: dict[str, tuple[float, Callable[[str], int]]] = {}
        self._lock = threading.Lock()
        self._tick, self._fired = tick, False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="leadbot-watchdog", daemon=True)
        self._thread.start()

    @staticmethod
    def _hard_exit(code: int) -> None:
        for h in logging.root.manager.loggerDict.values():
            for hh in getattr(h, "handlers", []):
                try:
                    hh.flush()
                except Exception:
                    pass
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(code)

    def arm(self, name: str, seconds: float, on_expire: Callable[[str], int]) -> None:
        """(Re)arm deadline `name`. on_expire(name) runs in the watchdog thread and returns the exit code."""
        with self._lock:
            self._deadlines[name] = (time.time() + seconds, on_expire)

    def disarm(self, name: str) -> None:
        with self._lock:
            self._deadlines.pop(name, None)

    @contextmanager
    def guard(self, name: str, seconds: float, on_expire: Callable[[str], int]) -> Iterator[None]:
        """Bound one call. If it has not returned after `seconds`, the run ends via on_expire(name)."""
        self.arm(name, seconds, on_expire)
        try:
            yield
        finally:
            self.disarm(name)

    def close(self) -> None:
        """Normal completion: no deadline may fire any more. Blocks while a handler is mid-flight (it then exits)."""
        with self._lock:
            self._deadlines.clear()
            self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            with self._lock:
                now = time.time()
                due = [(t, n, h) for n, (t, h) in self._deadlines.items() if t <= now]
                if not due or self._fired:
                    continue
                self._fired = True
                _, name, handler = min(due, key=lambda x: x[0])
                self._deadlines.clear()
                try:
                    code = handler(name)
                except BaseException as e:  # a handler bug must still end the run
                    print(f"watchdog handler failed: {type(e).__name__}: {e}", file=sys.stderr)
                    code = 3
                self._exit(code)
                return


@contextmanager
def maybe_guard(wd: "Watchdog | None", name: str, seconds: float, on_expire: Callable[[str], int] | None) -> Iterator[None]:
    if wd is None or on_expire is None:
        yield
    else:
        with wd.guard(name, seconds, on_expire):
            yield
