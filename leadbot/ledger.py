"""Submission ledger: every live submit creates a real lead, so one domain gets one attempt.

`submitted.json` records each domain at the moment BEFORE the submit click (so a crash or a
timeout right after the click still leaves a record), then updates the status afterwards.
A second live submit to a recorded domain is refused when an earlier attempt MAY HAVE CREATED A LEAD
(CONFIRMED, SUBMITTED_UNCONFIRMED, no recorded outcome = crash, or a click error). It is allowed automatically when
every earlier attempt provably created none (BLOCKED, or FAILED_SUBMIT from validation errors).
`allow_resubmit` overrides the refusal.
Only attempts that reach the click are recorded; runs that fail earlier leave no entry.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_PATH = Path("submitted.json")


class ResubmitRefused(Exception):
    """Raised when a live submit targets a domain that is already in the ledger."""


def domain_key(url: str) -> str:
    """Registrable-ish key: host without 'www.', last two labels (www.x.com and shop.x.com collide on purpose:
    one dealership, one lead)."""
    host = urlparse(url if "//" in url else "//" + url).netloc.lower().split(":")[0].removeprefix("www.")
    return ".".join(host.split(".")[-2:]) or host


def load(path: Path = DEFAULT_PATH) -> dict:
    if not path.exists():
        return {"domains": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("domains", {})
    return data


def _save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # atomic: a crash never leaves a half-written ledger


LEAD_FREE_STATUSES = {"BLOCKED", "FAILED_SUBMIT"}


def may_have_created_lead(attempt: dict) -> bool:
    """True unless the recorded outcome shows the site rejected the submission. A missing outcome (crash after
    the click) and a click error are treated as 'maybe': after a click we cannot know."""
    status, reason = attempt.get("status"), attempt.get("reason") or ""
    if status not in LEAD_FREE_STATUSES:
        return True
    return reason.startswith("CLICK_ERROR")


def check(url: str, path: Path = DEFAULT_PATH, allow_resubmit: bool = False) -> None:
    """Raise ResubmitRefused if an earlier live attempt on `url`'s domain may have created a lead."""
    entry = load(path)["domains"].get(domain_key(url))
    if not entry or allow_resubmit:
        return
    risky = [a for a in entry["attempts"] if may_have_created_lead(a)]
    if risky:
        last = risky[-1]
        why = {None: "has no recorded outcome (the run may have crashed after the click)"}.get(
            last.get("status"), f"ended as {last['status']} ({(last.get('reason') or '')[:60]})")
        raise ResubmitRefused(
            f"{domain_key(url)} was already submitted live at {last['at']}; that attempt {why}, so it may have created "
            f"a real lead at the dealership. Pass --allow-resubmit to submit again anyway.")


def record_attempt(url: str, run_dir: str, path: Path = DEFAULT_PATH, allow_resubmit: bool = False) -> None:
    """Call immediately BEFORE clicking submit. Re-checks the ledger, then writes the entry."""
    check(url, path, allow_resubmit)
    data = load(path)
    entry = data["domains"].setdefault(domain_key(url), {"attempts": []})
    entry["attempts"].append({"at": datetime.now().isoformat(timespec="seconds"), "url": url, "run_dir": str(run_dir),
                              "status": None, "resubmit": allow_resubmit})
    _save(path, data)


def record_outcome(url: str, status: str, reason: str, path: Path = DEFAULT_PATH) -> None:
    """Call after verification: fills in the status of the latest attempt."""
    data = load(path)
    entry = data["domains"].get(domain_key(url))
    if entry:
        entry["attempts"][-1].update(status=status, reason=reason)
        _save(path, data)
