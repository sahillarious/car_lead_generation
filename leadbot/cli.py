"""CLI: python -m leadbot <homepage_url> [--live] [--headed] [--out DIR]"""
from __future__ import annotations

import argparse
from pathlib import Path

from .pipeline import run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="leadbot", description="Dealership lead-form tester (deterministic, no LLM).")
    ap.add_argument("url", help="dealership homepage URL")
    ap.add_argument("--live", action="store_true", help="actually submit the form (default: dry run)")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--browser-channel", default=None, help="chrome | msedge | chromium (bundled). Default: installed Chrome, else Edge, else bundled Chromium")
    ap.add_argument("--allow-resubmit", action="store_true", help="allow a live submit to a domain already in the ledger")
    ap.add_argument("--ledger", default="submitted.json", help="submission ledger path (default: submitted.json)")
    ap.add_argument("--budget", type=float, default=120.0, help="per-site time budget in seconds (default 120): ends the run as TIMEOUT, or BLOCKED if a block is visible")
    ap.add_argument("--verify-budget", type=float, default=20.0, help="hard limit in seconds for the post-submit verification phase (default 20)")
    ap.add_argument("--out", default="runs", help="evidence directory (default: runs)")
    a = ap.parse_args(argv)
    res, d = run(a.url, a.live, a.headed, a.browser_channel, Path(a.out), a.allow_resubmit, Path(a.ledger),
                  budget_s=a.budget, verify_budget_s=a.verify_budget)
    print(f"\n{res.status}: {res.reason}\nevidence: {d}")
    return 0 if res.status in ("CONFIRMED", "DRY_RUN_OK") else 1
