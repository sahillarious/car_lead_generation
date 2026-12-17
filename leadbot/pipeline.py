"""Orchestrates stages: HOMEPAGE -> INVENTORY -> VDP -> FORM (-> SUBMIT -> VERIFY in Stage 3)."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

from . import browser, budget, consent, form, inventory, ledger, overlays, submit, timing, vehicle
from .dealer import detect_platform, extract_zip, single_platform
from .evidence import Evidence
from .models import BLOCKED, CONFIRMED, DRY_RUN_OK, TIMEOUT, RunResult, StageResult
from .watchdog import Watchdog

HARD_GRACE_S = 20.0  # the hard (watchdog) site deadline = budget + this: it only fires when a call is stuck


def normalize_url(url: str) -> str:
    return url if "://" in url else "https://" + url


def stage_homepage(page: Page, url: str, ev: Evidence) -> StageResult:
    t0 = time.time()
    detail: dict = {}
    blocked = None
    try:
        resp = browser.navigate(page, url, ev.log)
        status = resp.status if resp else None
        detail.update(final_url=page.url, http_status=status, title=page.title())
        blocked = browser.detect_block(page, status)
        if blocked:
            ok, reason = False, "BLOCKED"
        elif status and status >= 400:
            ok, reason = False, f"HTTP_{status}"
        else:
            ok, reason = True, "OK"
    except Exception as e:
        ok, reason = False, "NAV_ERROR"
        detail["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    return StageResult("HOMEPAGE", ok, reason, detail, blocked, round(time.time() - t0, 2),
                       ev.screenshot(page, "homepage"))


def run(url: str, live: bool, headed: bool, channel: str | None, out: Path,
        allow_resubmit: bool = False, ledger_path: Path = ledger.DEFAULT_PATH,
        budget_s: float = budget.DEFAULT_SECONDS, verify_budget_s: float = submit.VERIFY_BUDGET_S,
        exit_fn: Any = None) -> tuple[RunResult, Path]:
    """One site, start to finish. Two clocks protect it: the per-site budget (`budget_s`, cooperative, ends the run as
    TIMEOUT/BLOCKED with a screenshot) and a hard watchdog thread (budget + 20 s before the click; `verify_budget_s`
    after it) that writes the result and exits the process even if a Playwright call is blocked. `exit_fn` replaces
    os._exit in tests."""
    url = normalize_url(url)
    if live:
        try:  # one real lead per domain: refuse BEFORE launching a browser
            ledger.check(url, ledger_path, allow_resubmit)
        except ledger.ResubmitRefused as e:
            raise SystemExit(f"REFUSED: {e}")
    ev = Evidence(out, url)
    res = RunResult(input_url=url, live=live, status="IN_PROGRESS", started_at=datetime.now().isoformat(timespec="seconds"))
    t0 = time.time()
    overlays.WIDGET_ACTIONS.clear()
    consent.reset()
    timing.reset()
    ev.log.info("run %s (%s) budget=%ss", url, "LIVE" if live else "dry-run", budget_s)
    cur = {"stage": "HOMEPAGE"}
    st = submit.LiveState()
    wd = Watchdog(exit_fn)

    def visit(u: str) -> None:  # urls_visited: each URL once, in first-visit order
        if u and u not in res.urls_visited:
            res.urls_visited.append(u)

    def stamp_timings() -> None:
        res.timings = {"stages": {s.stage: s.seconds for s in res.stages}, "steps": timing.snapshot()}

    def finish(stage: StageResult | None, verdict: Any = None, forced: tuple[str, str] | None = None) -> None:
        res.total_seconds = round(time.time() - t0, 2)
        stamp_timings()
        res.widgets_dismissed = list(overlays.WIDGET_ACTIONS)
        res.banner_dismissed = [e for e in consent.EVENTS if e["dismissed"]]
        res.banner_not_dismissed = [e for e in consent.EVENTS if not e["dismissed"]]
        if forced is not None:
            res.status, res.reason = forced
        elif verdict is not None:  # live: the verdict decides the final status
            res.status, res.reason, res.signals, res.verdict = verdict.status, verdict.reason, verdict.signals, verdict.to_dict()
        elif stage and not stage.ok:
            if stage.blocked:
                res.status, res.reason = BLOCKED, f"{stage.stage}: {stage.blocked}"
            else:
                res.status, res.reason = f"FAILED_{stage.stage}", stage.reason
        else:
            res.status, res.reason = DRY_RUN_OK, "form filled and read back; nothing submitted"
        ev.write_result(res)
        ev.log.info("FINAL %s - %s", res.status, res.reason)

    def step(stage: StageResult) -> bool:
        res.stages.append(stage)
        for a in stage.detail.get("attempts", []):
            if a.get("url"):
                visit(a["url"])
        if not stage.ok:
            finish(stage)
        else:
            stamp_timings()
            ev.write_result(res)  # partial result.json after every stage: a hang later still leaves this behind
        return stage.ok

    def live_stages(verdict: Any, t1: float, shot: str | None = None) -> None:
        res.stages.append(StageResult("SUBMIT", True, "CLICKED_ONCE" if st.clicked else "CLICK_ATTEMPTED",
                                      {"button": st.button}, None, round(time.time() - t1, 2), None))
        res.stages.append(StageResult("VERIFY", verdict.status == CONFIRMED, verdict.status,
                                      {"polls": st.polls, "signals": verdict.signals, "negatives": verdict.negatives,
                                       "network_calls": len(st.recorder.calls()) if st.recorder else 0,
                                       "evidence": ["network_events.jsonl", "submit_network.json", "verdict.json"]},
                                      verdict.negatives.get("blocked"), round(time.time() - t1, 2), shot))

    def on_site_expire(name: str) -> int:  # watchdog thread: a call has been stuck past budget + grace, before the click
        res.stages.append(StageResult(cur["stage"], False, "HARD_TIMEOUT",
                                      {"note": "a browser call did not return; no screenshot possible"}, None, 0.0, None))
        finish(None, forced=(TIMEOUT, f"SITE_BUDGET_HARD: stuck during {cur['stage']} ({budget_s:.0f}s budget)"))
        print(f"\n{res.status}: {res.reason}\nevidence: {ev.dir}", flush=True)
        return 1

    def on_post_click_expire(name: str) -> int:  # watchdog thread: verification stalled AFTER the click
        verdict = submit.timeout_verdict(st, name)
        ev.log.info("WATCHDOG: verification stalled in %s -> %s", name, verdict.status)
        submit.write_verify_evidence(ev, st, verdict)
        if st.attempted:
            ledger.record_outcome(url, verdict.status, verdict.reason, ledger_path)
        live_stages(verdict, t0)
        finish(None, verdict)
        print(f"\n{res.status}: {res.reason}\nevidence: {ev.dir}", flush=True)
        return 0 if res.status == CONFIRMED else 1

    ev.write_result(res)
    budget.start(budget_s)
    wd.arm("site", budget_s + HARD_GRACE_S, on_site_expire)

    def stages(page: Page) -> None:
        hp = stage_homepage(page, url, ev)
        visit(hp.detail.get("final_url", url))
        if not step(hp):
            return
        cur["stage"] = "INVENTORY"
        res.platform_fingerprints = [x for x in detect_platform(page.content()) if x != "unknown"]
        res.platform = single_platform(res.platform_fingerprints)
        res.dealer_zip, zsrc = extract_zip(page)
        ev.log.info("platform=%s (fingerprints: %s) dealer_zip=%s (%s)", res.platform, res.platform_fingerprints, res.dealer_zip, zsrc)
        inv = inventory.find_inventory(page, hp.detail["final_url"], ev)
        if not step(inv):
            return
        cur["stage"] = "VDP"
        vdp = vehicle.find_vehicle(page, inv.detail["url"], ev)
        if vdp.ok:
            res.vehicle = vdp.detail["vehicle"]
            visit(res.vehicle["url"])
        if not step(vdp):
            return
        cur["stage"] = "FORM"
        keep: dict = {}
        frm = form.find_and_fill(page, ev, res.dealer_zip, res.vehicle, keep)
        res.form_info = {k: frm.detail[k] for k in ("form_heading", "vehicle_title_near_form", "page_vehicle_title", "form_kind", "tie_evidence", "consent_ticked") if k in frm.detail}
        if not step(frm):
            return
        if not live:
            finish(None)  # dry run ends here: nothing is submitted
            return
        cur["stage"] = "SUBMIT"
        budget.check("submit")
        t1 = time.time()
        verdict, extra = submit.submit_and_verify(page, keep["form"], url, ev, ledger_path, allow_resubmit, state=st, wd=wd,
                                                  on_expire=on_post_click_expire, verify_budget_s=verify_budget_s)
        if extra.get("clicked"):
            live_stages(verdict, t1)
        else:  # failed before (or at) the click
            stage = "FORM" if verdict.status == "FAILED_FORM" else "SUBMIT"
            res.stages.append(StageResult(stage, False, verdict.reason, {"multi_step": extra.get("multi_step"), "consent_banner": extra.get("consent_banner")}, None, round(time.time() - t1, 2), ev.screenshot(page, "submit_failed")))
        finish(None, verdict)

    def on_budget(page: Page, e: budget.SiteTimeout) -> None:
        shot, blocked = ev.screenshot(page, "timeout"), None
        try:
            blocked = browser.detect_block(page, None)
            blocked = None if blocked in browser.EMBEDDED_WIDGET_KINDS else blocked
        except Exception:
            pass
        res.stages.append(StageResult(cur["stage"], False, "SITE_BUDGET", {"budget_s": budget_s, "stopped_at": e.where},
                                      blocked, round(time.time() - t0, 2), shot))
        finish(None, forced=(BLOCKED, f"{cur['stage']}: {blocked}") if blocked else
               (TIMEOUT, f"SITE_BUDGET: {budget_s:.0f}s spent during {cur['stage']} (stopped at {e.where})"))

    try:
        with browser.open_page(headed, channel, res.browser) as page:
            ev.log.info("browser: %s %s (headless=%s)", res.browser.get("used"), res.browser.get("version"), not headed)
            try:
                stages(page)
            except budget.SiteTimeout as e:
                on_budget(page, e)
    except Exception as e:
        if res.status == "IN_PROGRESS":  # keep what we have: never leave a result.json that says nothing
            res.status, res.reason, res.total_seconds = "ERROR", f"{cur['stage']}: {type(e).__name__}: {str(e)[:200]}", round(time.time() - t0, 2)
            ev.write_result(res)
        raise
    finally:
        wd.close()
        budget.stop()
    return res, ev.dir
