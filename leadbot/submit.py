"""SUBMIT + VERIFY (live only). Clicks submit EXACTLY ONCE.

There is no retry, loop or second click anywhere in this module (tests/test_live.py asserts the source holds
a single `.click(` and that a failing submit is clicked once). If the click errors, the run reports
FAILED_SUBMIT and stops; the ledger entry written before the click stays, because after a click we cannot know
whether a lead was created.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import Frame, Page

from . import budget, consent, ledger
from .form import FINAL_RX, NEXT_RX, _gkey, advance_if_safe, final_consent_check, multi_step_button
from .overlays import ensure_clickable
from .models import BLOCKED, CONFIRMED, SUBMITTED_UNCONFIRMED
from .verify import NetworkRecorder, Observation, Verdict, all_signals_evidence, evaluate, page_lines, wait_for_verdict
from .watchdog import Watchdog, maybe_guard

VERIFY_BUDGET_S = 20.0   # hard limit for the whole post-click phase (click + 15 s poll window + writing evidence)
SHOT_AFTER_S = 2.0       # the "what did the site do right after the click" screenshot

NOT_SUBMIT_RX = re.compile(r"close|cancel|reset|clear|back|previous|prev\b|search|chat|sign in|log ?in|subscribe|newsletter|call|text us|directions", re.I)

_CANDS_JS = """(idx) => {
  const first = document.querySelector(`[data-leadbot-idx="${idx}"]`); if (!first) return [];
  document.querySelectorAll('[data-leadbot-submit]').forEach(e => e.removeAttribute('data-leadbot-submit'));
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const SEL = 'button, input[type=submit], input[type=button], input[type=image], [role=button]';
  const out = [], seen = new Set();
  const add = (b, stage) => {
    if (seen.has(b) || !vis(b)) return; seen.add(b);
    const isSubmit = (b.tagName === 'BUTTON' || b.tagName === 'INPUT') && b.type === 'submit';
    b.setAttribute('data-leadbot-submit', out.length);
    out.push({n: out.length, text: (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().slice(0, 50), submit: isSubmit, disabled: !!b.disabled, stage});
  };
  // Stage 0: the form's own controls (or, with no <form>, the nearest ancestor that holds any control), plus controls
  // linked to the form by form="id" wherever they sit in the document.
  const form = first.form;
  let root = form;
  if (!root) { root = first.parentElement; for (let i = 0; i < 8 && root && !root.querySelector(SEL); i++) root = root.parentElement; }
  if (root) root.querySelectorAll(SEL).forEach(b => add(b, 0));
  if (form && form.id) document.querySelectorAll(`[form="${CSS.escape(form.id)}"]`).forEach(b => { if (b.matches(SEL)) add(b, 0); });
  // Stage 1: many modals keep their submit in a footer OUTSIDE the form / field container. Widen to the dialog or
  // fixed-position container that holds the fields (and no further: a different dialog is never searched).
  let box = null;
  for (let n = first.parentElement; n && n !== document.body; n = n.parentElement) {
    if (n.matches('dialog, [role=dialog], [role=alertdialog], [aria-modal=true]') || getComputedStyle(n).position === 'fixed') { box = n; break; }
  }
  if (box) box.querySelectorAll(SEL).forEach(b => add(b, 1));
  return out;
}"""


def pick_submit(cands: list[dict]) -> dict | None:
    """Choose the submit control among a form's visible buttons (pure). Score: type=submit +3, submit-ish wording
    +2, Continue/Next -5, close/cancel/search/... -6. Disabled buttons never. Needs a score >= 1."""
    best, best_score = None, 0
    for c in cands:
        if c["disabled"]:
            continue
        t = c["text"]
        score = 3 * c["submit"] + 2 * bool(FINAL_RX.search(t)) - 5 * bool(NEXT_RX.search(t)) - 6 * bool(NOT_SUBMIT_RX.search(t))
        if score > best_score:
            best, best_score = c, score
    return best


def find_submit_button(form: dict) -> Any | None:
    fr: Frame = form["frame"]
    first = next(f for f in form["group"]["fields"] if f["state"] == "ok")
    cands = fr.evaluate(_CANDS_JS, first["idx"])
    pick = pick_submit([c for c in cands if c["stage"] == 0]) or pick_submit(cands)  # the form's own control first, then the whole dialog
    return fr.locator(f'[data-leadbot-submit="{pick["n"]}"]') if pick else None


@dataclass
class LiveState:
    """Plain-Python record of the post-click phase. The watchdog thread builds the verdict from THIS (never from the
    browser), so it must be updated as evidence arrives."""
    attempted: bool = False       # set just before the click call: after this a lead may exist
    clicked: bool = False
    button: str = ""
    before_url: str = ""
    recorder: NetworkRecorder | None = None
    last_obs: Observation | None = None
    polls: int = 0
    stalled_in: str = ""


def timeout_verdict(st: LiveState, label: str) -> Verdict:
    """Verdict when verification did not finish. A stalled call is NOT a failed submit (it may be a successful redirect
    that stalled evaluate()): the verdict is SUBMITTED_UNCONFIRMED: VERIFY_TIMEOUT with whatever signals were collected.
    Genuine evidence still wins: 2+ signals already seen stay CONFIRMED, a known block stays BLOCKED."""
    obs = st.last_obs or Observation(url_before=st.before_url, url_after=st.before_url)
    obs = Observation(**{**obs.__dict__, "calls": st.recorder.calls() if st.recorder else obs.calls})
    v = evaluate(obs)
    neg = {**v.negatives, "stalled_in": label, "last_poll_decision": f"{v.status}: {v.reason}"}
    v.evidence["all_signals"] = all_signals_evidence(v.signals, {}, obs)
    if v.status in (CONFIRMED, BLOCKED):
        return Verdict(v.status, v.reason + f" (verification stalled in {label})", v.signals, neg, v.evidence, v.caveats)
    return Verdict(SUBMITTED_UNCONFIRMED, "VERIFY_TIMEOUT", v.signals, neg, v.evidence, v.caveats)


def write_verify_evidence(ev: Any, st: LiveState, verdict: Verdict) -> None:
    ev.write_json("submit_network.json", {"calls": [c.summary() for c in (st.recorder.calls() if st.recorder else [])],
                                          "polls": st.polls, "note": "field names only; values are never stored"})
    ev.write_json("verdict.json", verdict.to_dict())


def submit_and_verify(page: Page, form: dict, url: str, ev: Any, ledger_path: Path, allow_resubmit: bool,
                      poll_ms: int = 250, timeout_s: float = 15.0, state: LiveState | None = None,
                      wd: Watchdog | None = None, on_expire: Any = None,
                      verify_budget_s: float = VERIFY_BUDGET_S) -> tuple[Verdict, dict]:
    """Returns (verdict, extra) where extra holds {clicked, polls, button, network}. Pre-click failures come back
    as Verdict(FAILED_FORM / FAILED_SUBMIT) with clicked=False and NO ledger entry.
    `wd`/`on_expire`: the post-click watchdog. Armed right before the click (the site budget is released then); if
    the whole phase, or one call in it, stalls, on_expire runs in the watchdog thread and the process exits."""
    log = ev.log
    st = state or LiveState()
    extra: dict[str, Any] = {"clicked": False}
    steps = multi_step_button(form["group"]["buttons"])
    if steps:  # Continue/Next only in live mode, and only if the next step adds no fields
        adv = advance_if_safe(page, form, steps, log, live=True)
        extra["multi_step"] = {"next_button": steps, **adv}
        if not adv["ok"]:
            return Verdict("FAILED_FORM", adv["reason"], []), extra
    btn = find_submit_button(form)
    if btn is None:
        return Verdict("FAILED_SUBMIT", "NO_SUBMIT_BUTTON", []), extra
    extra["button"] = st.button = (btn.inner_text(timeout=2000) or btn.get_attribute("value") or "").strip()[:50]
    # A consent banner that appeared late may sit on the button. Judged first (before ensure_clickable would try its own
    # close-control heuristics) so the order is always: Deny/Reject/Necessary-only, then Close. This is NOT the submit click.
    ban = consent.dismiss_banner(page, btn, log, "submit", "covering")
    if ban["found"]:
        extra["consent_banner"] = {k: ban.get(k) for k in ("dismissed", "control", "rank", "seen")}
    if ban["dismissed"]:
        ok, why = consent.ensure_form_intact(page, form, log)
        ban["event"]["form_restored"] = why
        if not ok:  # never submit a degraded form
            return Verdict("FAILED_SUBMIT", f"FORM_LOST_AFTER_BANNER: {why}"[:150], []), extra
        btn = find_submit_button(form)
        if btn is None:
            return Verdict("FAILED_SUBMIT", "NO_SUBMIT_BUTTON", []), extra
        extra["button"] = st.button = (btn.inner_text(timeout=2000) or btn.get_attribute("value") or "").strip()[:50]
    ok, why = final_consent_check(page, form, log)   # one more look at required consent boxes, right before the click
    extra["consent_final_check"] = why
    if not ok:  # a required box we cannot or must not tick: the site would reject the form, so do not click
        return Verdict("FAILED_FORM", f"REQUIRED_CHECKBOX: {why}"[:150], []), extra
    if not ensure_clickable(page, btn, log):
        if ban["found"] and not ban["dismissed"]:
            log.info("consent-banner: submit stays covered; controls seen: %s", ban["seen"])
        return Verdict("FAILED_SUBMIT", "SUBMIT_NOT_CLICKABLE", []), extra

    before_url, before_lines, key = page.url, page_lines(page), _gkey(form)
    st.before_url = before_url
    st.recorder = recorder = NetworkRecorder(page.context, sink=lambda row: ev.append_jsonl("network_events.jsonl", row))
    ledger.record_attempt(url, str(ev.dir), ledger_path, allow_resubmit)  # BEFORE the click
    log.info("LIVE: clicking %r once", extra["button"])
    guard = (lambda name, secs: wd.guard(name, secs, on_expire)) if wd and on_expire else None
    budget.freeze()  # past the point of no return: the site budget no longer applies, only the post-click watchdog
    if wd:
        wd.disarm("site")
    if wd and on_expire:
        wd.arm("post_click", verify_budget_s, on_expire)  # everything from here on has a hard wall-clock limit
    st.attempted = True
    t_click = time.time()
    try:
        btn.click(timeout=5000)
        st.clicked = extra["clicked"] = True
    except Exception as e:
        recorder.stop()
        if wd:
            wd.disarm("post_click")
        verdict = Verdict("FAILED_SUBMIT", f"CLICK_ERROR: {type(e).__name__}", [])
        ledger.record_outcome(url, verdict.status, verdict.reason, ledger_path)
        return verdict, extra

    shot = {"done": False}

    def on_poll(polls: int, elapsed: float, obs: Observation) -> None:
        st.polls, st.last_obs = polls, obs

    def before_poll(elapsed: float) -> None:
        if not shot["done"] and elapsed >= SHOT_AFTER_S - 0.01:  # ~2 s after the click, whatever the poll verdict is
            shot["done"] = True
            with maybe_guard(wd, "screenshot", 8.0, on_expire):
                ev.screenshot(page, "post_click_2s")

    verdict, obs, polls = wait_for_verdict(page, recorder, before_url, before_lines, key, poll_ms, timeout_s,
                                           guard=guard, on_poll=on_poll, before_poll=before_poll,
                                           body_delay_s=SHOT_AFTER_S)
    st.last_obs, st.polls = obs, polls
    extra.update(polls=polls, network=[c.summary() for c in obs.calls])
    write_verify_evidence(ev, st, verdict)
    with maybe_guard(wd, "screenshot", 8.0, on_expire):
        ev.screenshot(page, "submit_result")
    ledger.record_outcome(url, verdict.status, verdict.reason, ledger_path)
    if wd:
        wd.disarm("post_click")
    return verdict, extra
