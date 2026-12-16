"""Run leadbot over a text file of URLs, sequentially (never parallel). Writes CSV + markdown summary.

Usage: python run_batch.py urls.txt [--out runs] [--live] [--headed] [--browser-channel chrome]
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime
from pathlib import Path

import json
import re
import subprocess
import sys
from types import SimpleNamespace

COLS = ["site", "browser", "platform", "stage_reached", "status", "reason", "vehicle", "vehicle_heuristics",
        "form_mode", "form_origin", "filled", "skipped", "seconds", "evidence"]


def run(url, live, headed, channel, out: Path, allow_resubmit, ledger_path: Path, budget_s: float = 120.0):
    """One site in its OWN process (python -m leadbot): the hard watchdog may end that process with os._exit when a
    browser call is stuck, which must never take the batch down with it. Returns (result-like, evidence_dir)."""
    cmd = [sys.executable, "-m", "leadbot", url, "--out", str(out), "--ledger", str(ledger_path), "--budget", str(budget_s)]
    cmd += (["--live"] if live else []) + (["--headed"] if headed else []) + (["--allow-resubmit"] if allow_resubmit else [])
    cmd += ["--browser-channel", channel] if channel else []
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=budget_s + 120)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"site process killed after {budget_s + 120:.0f}s (hard limit)")
    text = p.stdout + p.stderr
    if "REFUSED:" in text and "evidence:" not in p.stdout:
        raise SystemExit(text[text.index("REFUSED:"):].strip())
    m = re.findall(r"^evidence: (.+)$", p.stdout, re.M)
    if not m or not (Path(m[-1]) / "result.json").exists():
        raise RuntimeError(f"no result.json (exit {p.returncode}): {text.strip()[-150:]}")
    d = Path(m[-1])
    r = json.loads((d / "result.json").read_text(encoding="utf-8"))
    r["stages"] = [SimpleNamespace(**s) for s in r["stages"]]
    return SimpleNamespace(**r), d


def summarize(res, d: Path) -> dict:
    last = res.stages[-1] if res.stages else None
    frm = next((s for s in res.stages if s.stage == "FORM"), None)
    fd = frm.detail if frm else {}
    v = res.vehicle or {}
    return {
        "site": res.input_url, "browser": f'{res.browser.get("used", "")} {res.browser.get("version", "")}'.strip(), "platform": "/".join(res.platform), "stage_reached": last.stage if last else "-",
        "status": res.status, "reason": res.reason, "vehicle": v.get("title", ""),
        "vehicle_heuristics": "+".join(v.get("heuristics", [])) or v.get("source", ""),
        "form_mode": (fd.get("mode", "") + (f" via '{fd['trigger']}'" if fd.get("trigger") else "")) if fd else "",
        "form_origin": fd.get("form_origin", ""),
        "filled": ", ".join(f"{x['role']}={'ok' if x['ok'] else 'BAD'}" for x in fd.get("filled", [])),
        "skipped": ", ".join(f"{x['role']}({x['reason']})" for x in fd.get("skipped", [])
                             if not x["reason"].startswith("not-visible")),
        "seconds": res.total_seconds, "evidence": str(d),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("urls_file")
    ap.add_argument("--out", default="runs")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--browser-channel", default=None, help="chrome | msedge | chromium; default chrome, then msedge, then bundled")
    ap.add_argument("--max-live", type=int, default=None,
                    help="REQUIRED with --live: stop the batch after this many live submit attempts (a click happened)")
    ap.add_argument("--budget", type=float, default=120.0, help="per-site time budget in seconds (default 120)")
    ap.add_argument("--allow-resubmit", action="store_true")
    ap.add_argument("--ledger", default="submitted.json")
    a = ap.parse_args()
    if a.live and (a.max_live is None or a.max_live < 1):
        ap.error("--live in a batch needs --max-live N (N >= 1): one command must never submit to every site by accident")
    urls = [u.strip() for u in Path(a.urls_file).read_text().splitlines() if u.strip() and not u.startswith("#")]
    rows, live_attempts = [], 0
    for u in urls:
        if a.live and live_attempts >= a.max_live:
            rows.append({c: "" for c in COLS} | {"site": u, "status": "SKIPPED_MAX_LIVE", "reason": f"--max-live {a.max_live} reached"})
            continue
        try:
            res, d = run(u, a.live, a.headed, a.browser_channel, Path(a.out), a.allow_resubmit, Path(a.ledger), a.budget)
            rows.append(summarize(res, d))
            live_attempts += any(st.stage == "SUBMIT" for st in res.stages)  # a click happened
        except SystemExit as e:  # ledger refusal: record it, keep going
            rows.append({c: "" for c in COLS} | {"site": u, "status": "REFUSED", "reason": str(e)[:150]})
        except Exception as e:  # one site must never stop the batch
            rows.append({c: "" for c in COLS} | {"site": u, "status": "ERROR", "reason": f"{type(e).__name__}: {e}"[:150]})
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = Path(a.out)
    base.mkdir(exist_ok=True)
    with open(base / f"summary_{stamp}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, COLS)
        w.writeheader()
        w.writerows(rows)
    md = ["| " + " | ".join(COLS) + " |", "|" + "---|" * len(COLS)]
    md += ["| " + " | ".join(str(r.get(c, "")).replace("|", "/") for c in COLS) + " |" for r in rows]
    (base / f"summary_{stamp}.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
