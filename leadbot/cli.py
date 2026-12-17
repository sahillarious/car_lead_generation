"""CLI: python -m leadbot <homepage_url> [--dry-run] [--headed] [--out DIR]

DEFAULT IS LIVE: without --dry-run the form is really submitted (one click, one lead at a real dealership)."""
from __future__ import annotations

import argparse
from pathlib import Path

from .ledger import domain_key
from .pipeline import run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="leadbot", description="Dealership lead-form tester (deterministic, no LLM).")
    ap.add_argument("url", help="dealership homepage URL")
    ap.add_argument("--dry-run", action="store_true", help="fill the form but do NOT submit (the default is a LIVE submission)")
    ap.add_argument("--live", action="store_true", help="accepted for old scripts; live is already the default")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--browser-channel", default=None, help="chrome | msedge | chromium (bundled). Default: installed Chrome, else Edge, else bundled Chromium")
    ap.add_argument("--allow-resubmit", action="store_true", help="allow a live submit to a domain already in the ledger")
    ap.add_argument("--ledger", default="submitted.json", help="submission ledger path (default: submitted.json)")
    ap.add_argument("--budget", type=float, default=120.0, help="per-site time budget in seconds (default 120): ends the run as TIMEOUT, or BLOCKED if a block is visible")
    ap.add_argument("--verify-budget", type=float, default=20.0, help="hard limit in seconds for the post-submit verification phase (default 20)")
    ap.add_argument("--out", default="runs", help="evidence directory (default: runs)")
    a = ap.parse_args(argv)
    if a.dry_run and a.live:
        ap.error("--dry-run and --live contradict each other")
    live = not a.dry_run
    if live:  # first thing printed: a real lead is about to be created
        print(f"LIVE: submitting to {domain_key(a.url)}", flush=True)
    res, d = run(a.url, live, a.headed, a.browser_channel, Path(a.out), a.allow_resubmit, Path(a.ledger),
                  budget_s=a.budget, verify_budget_s=a.verify_budget)
    print(f"\n{res.status}: {res.reason}\nevidence: {d}")
    return 0 if res.status in ("CONFIRMED", "DRY_RUN_OK") else 1
