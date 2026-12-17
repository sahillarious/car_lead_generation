"""Per-run evidence folder: screenshots, run.log, result.json."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .models import RunResult
from .timing import timed


def domain_of(url: str) -> str:
    host = urlparse(url if "//" in url else "//" + url).netloc.lower()
    return re.sub(r"[^a-z0-9.-]", "_", host.removeprefix("www.")) or "unknown"


SCREENSHOT_TIMEOUT_MS = 5000


class Evidence:
    def __init__(self, base: Path, url: str) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.dir = base / f"{stamp}_{domain_of(url)}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log = logging.getLogger(f"leadbot.{self.dir.name}")
        self.log.setLevel(logging.INFO)
        self.log.handlers.clear()
        self.log.propagate = False
        fmt = logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S")
        for h in (logging.FileHandler(self.dir / "run.log", encoding="utf-8"), logging.StreamHandler()):
            h.setFormatter(fmt)
            self.log.addHandler(h)
        self._n = 0

    def screenshot(self, page: Any, stage: str) -> str | None:
        self._n += 1
        name = f"{self._n:02d}_{stage.lower()}.png"
        try:
            with timed("screenshot"):
                page.screenshot(path=str(self.dir / name), full_page=False, timeout=SCREENSHOT_TIMEOUT_MS)
            return name
        except Exception as e:  # screenshots must never kill a run
            self.log.info("screenshot failed: %s", e)
            return None

    def write_json(self, name: str, data: Any) -> None:
        (self.dir / name).write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")

    def append_jsonl(self, name: str, row: Any) -> None:
        """Append one JSON line and close the file at once, so the evidence survives a hang or a kill."""
        with open(self.dir / name, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")

    def write_result(self, result: RunResult) -> None:
        self.write_json("result.json", result.to_dict())
