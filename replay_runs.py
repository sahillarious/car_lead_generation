"""Offline re-evaluation of recorded LIVE runs with the CURRENT verdict rules. No browser, no network.

    python replay_runs.py [runs_dir]          # prints every live run whose status/signals/reason would change

A run is rebuilt from its folder: calls from submit_network.json; url_before = the vehicle page the form was on; the page-UI
signals (thanks_text, thanks_url, form_gone) and error lines recorded in verdict.json are fed back as already-seen. Only
http_post_ok is recomputed from the recorded POSTs, which is exactly what a lead-POST rule change can affect."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from leadbot.verify import NetCall, Observation, evaluate

UI = ("thanks_text", "thanks_url", "form_gone")


def load(folder: Path) -> tuple[Observation, dict, dict] | None:
    try:
        v = json.loads((folder / "verdict.json").read_text(encoding="utf-8"))
        r = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        n = json.loads((folder / "submit_network.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not r.get("live") or v.get("status") in (None, "TIMEOUT"):
        return None
    ev = v.get("evidence", {})
    before = (r.get("vehicle") or {}).get("url") or r.get("input_url", "")
    obs = Observation(calls=[NetCall(**c) for c in n["calls"]], url_before=before, url_after=ev.get("url_after", before),
                      new_lines=list((v.get("negatives") or {}).get("errors", [])), form_before=True, form_after=True,
                      seen_signals=[s for s in v.get("signals", []) if s in UI])
    return obs, v, r


def replay(runs_dir: Path) -> list[dict]:
    rows = []
    for folder in sorted(runs_dir.iterdir()):
        got = load(folder) if folder.is_dir() else None
        if not got:
            continue
        obs, old, r = got
        new = evaluate(obs)
        lp = new.evidence.get("lead_post") or {}
        rows.append({"run": folder.name, "old_status": old["status"], "new_status": new.status, "old_signals": old.get("signals", []),
                     "new_signals": new.signals, "old_reason": old.get("reason", ""), "new_reason": new.reason,
                     "changed": (old["status"], old.get("signals")) != (new.status, new.signals),
                     "lead_post": f'{lp.get("status")} {lp.get("url", "")[-60:]} ({lp.get("why", "")})' if lp else "",
                     "not_counted": [(x["url"][-50:], x["why"]) for x in new.evidence.get("not_counted_posts", [])
                                     if "logging" in x["why"] or "carries only" in x["why"]]})
    return rows


if __name__ == "__main__":
    rows = replay(Path(sys.argv[1] if len(sys.argv) > 1 else "runs"))
    for x in rows:
        flag = "CHANGED" if x["changed"] else "same   "
        print(f'{flag} {x["run"]:55} {x["old_status"]:22} -> {x["new_status"]:22} {x["new_signals"]}')
        if x["lead_post"]:
            print(f'          lead_post: {x["lead_post"]}')
        for n in x["not_counted"]:
            print(f"          excluded: {n}")
    print(f'{len(rows)} live runs replayed, {sum(x["changed"] for x in rows)} changed')
