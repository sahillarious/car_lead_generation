"""Result objects shared by every pipeline stage."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# Pipeline order. The first failing stage stops the run.
STAGES = ["HOMEPAGE", "INVENTORY", "VDP", "FORM", "SUBMIT", "VERIFY"]

# Final statuses (FAILED_<stage> is built from STAGES).
CONFIRMED = "CONFIRMED"
SUBMITTED_UNCONFIRMED = "SUBMITTED_UNCONFIRMED"
BLOCKED = "BLOCKED"
DRY_RUN_OK = "DRY_RUN_OK"
TIMEOUT = "TIMEOUT"  # the per-site budget ran out (BLOCKED instead if a block was visible)


@dataclass
class StageResult:
    stage: str
    ok: bool
    reason: str  # short code, e.g. OK, NO_CANDIDATES, BLOCKED_CLOUDFLARE
    detail: dict[str, Any] = field(default_factory=dict)  # heuristics fired, urls, ...
    blocked: str | None = None  # kind of bot challenge, if any
    seconds: float = 0.0
    screenshot: str | None = None


@dataclass
class RunResult:
    input_url: str
    live: bool
    status: str = ""
    reason: str = ""
    stages: list[StageResult] = field(default_factory=list)
    urls_visited: list[str] = field(default_factory=list)
    vehicle: dict[str, Any] | None = None
    signals: list[str] = field(default_factory=list)
    platform: str = "unknown"  # exactly one fingerprint matched -> its name, else "unknown"
    platform_fingerprints: list[str] = field(default_factory=list)  # every fingerprint that matched (evidence)
    dealer_zip: str | None = None
    form_info: dict[str, Any] = field(default_factory=dict)  # heading, vehicle title near the form, form_kind
    verdict: dict[str, Any] = field(default_factory=dict)  # live runs: status, reason, signals, negatives
    widgets_dismissed: list[dict[str, Any]] = field(default_factory=list)  # floating widgets closed/hidden (display:none)
    banner_dismissed: list[dict[str, Any]] = field(default_factory=list)  # consent banners clicked away: control, container, timing
    banner_not_dismissed: list[dict[str, Any]] = field(default_factory=list)  # banners met with no privacy-preserving control
    browser: dict[str, Any] = field(default_factory=dict)  # which browser build produced this result
    started_at: str = ""
    total_seconds: float = 0.0
    timings: dict[str, Any] = field(default_factory=dict)  # {"stages": {stage: s}, "steps": {sub-step: {"s", "n"}}}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
