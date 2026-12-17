"""Consent banners that cover the form (a different job from browser.dismiss_consent, which runs once on page load).

A banner can appear LATE (after the form opened) and then sit on top of the submit button. This module finds such a
banner by STRUCTURE + WORDING (never by vendor): a fixed/sticky container spanning most of the viewport width, holding
buttons, with cookie / privacy / consent / tracking wording, that is not a lead form. It acts only when the banner
covers the target (the submit button; or, before filling, overlaps the form's own box).

The one action: click the most privacy-preserving control, in this order: Deny / Reject / Decline / Necessary-only /
Essential-only, then a Close (X). NEVER Accept / Allow / Agree, never Customize / Settings / Manage, never a control that
navigates to another URL. If nothing qualifies nothing is clicked and the controls seen are reported.

The banner click lives in `_click_banner_control` below. It is NOT the submit click (leadbot.submit holds that one, and a
test pins both facts).

After a dismissal the form must still be open with our values in it; if not, it is re-opened and re-filled ONCE through
the normal form path (`ensure_form_intact`), and if that fails the caller stops: submit is never clicked in a degraded state.
"""
from __future__ import annotations

import re
import time
from typing import Any

from playwright.sync_api import Locator, Page

from .overlays import _anchor
from .timing import timed, timed_fn  # noqa: F401

EVENTS: list[dict[str, Any]] = []   # every banner met this run (the pipeline copies them into result.json)
_t0 = time.time()


def reset() -> None:
    global _t0
    EVENTS.clear()
    _t0 = time.time()


DENY_RX = re.compile(
    r"^(reject|decline|deny|refuse|disagree|opt[\s-]?out)\b|(reject|decline|deny|refuse)\s+(all|non-?essential|optional|targeting|marketing|additional|cookies)|"
    r"(only|just)\s+(necessary|essential|required|functional)|(necessary|essential|required)(\s+cookies)?\s+only|^(necessary|essential)(\s+cookies)?$", re.I)
ACCEPT_RX = re.compile(r"\b(accept|allow|opt[\s-]?in)\b|(?<!dis)agree", re.I)
MANAGE_RX = re.compile(r"customi[sz]e|settings|manage|preferences|options|learn more|more info|policy", re.I)
CLOSE_RX = re.compile(r"^(close|dismiss|[x×✕✖]|close\s+(banner|dialog|notice|message|cookie\w*|popup))$", re.I)


def _label(c: dict) -> str:
    return (c.get("text") or c.get("aria") or "").strip()


def pick_control(controls: list[dict]) -> tuple[dict, str] | None:
    """Pure. -> (control, 'deny'|'close') or None. Accept/Allow/Customize/Settings/Manage and navigating controls never qualify."""
    usable = [c for c in controls if not c.get("navigates") and _label(c)]
    for c in usable:
        t = _label(c)
        if DENY_RX.search(t) and not ACCEPT_RX.search(t) and not MANAGE_RX.search(t):
            return c, "deny"
    for c in usable:
        if CLOSE_RX.match(_label(c)):
            return c, "close"
    for c in controls:  # an icon-only close button: no text, an aria-label / title that says close
        if not c.get("navigates") and not (c.get("text") or "").strip() and CLOSE_RX.match((c.get("aria") or "").strip()):
            return c, "close"
    return None


_BANNER_JS = """([el, mode]) => {
  const vw = innerWidth;
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity) > 0.1; };
  const WORDS = /cookie|privacy|consent|tracking|gdpr|ccpa/i;
  // A container is a lead form only if it holds a VISIBLE email / tel input, a VISIBLE textarea, or a VISIBLE text input whose
  // name / label / placeholder reads like a name, email or phone field. Selects (e.g. a language picker), checkboxes, links and
  // buttons never disqualify a banner.
  const NON_TEXT = ['checkbox', 'radio', 'button', 'submit', 'hidden', 'image', 'reset', 'file', 'range', 'color'];
  const isLeadForm = n => [...n.querySelectorAll('input, textarea')].some(i => {
    if (!vis(i)) return false;
    const t = (i.type || 'text').toLowerCase();
    if (i.tagName === 'TEXTAREA' || t === 'email' || t === 'tel') return true;
    if (NON_TEXT.includes(t)) return false;
    const label = [i.name, i.id, i.placeholder, i.getAttribute('aria-label'), i.labels ? [...i.labels].map(l => l.innerText).join(' ') : ''].join(' ');
    return /name|e-?mail|phone|mobile|\\btel\\b/i.test(label);
  });
  document.querySelectorAll('[data-leadbot-consent]').forEach(e => e.removeAttribute('data-leadbot-consent'));
  if (mode === 'covering') el.scrollIntoView({block: 'center', inline: 'center'});
  const found = [];
  for (const n of document.body.querySelectorAll('*')) {
    const s = getComputedStyle(n);
    if ((s.position !== 'fixed' && s.position !== 'sticky') || !vis(n)) continue;
    const b = n.getBoundingClientRect();
    if (b.width < 0.6 * vw || b.height < 25) continue;                       // spans most of the viewport width
    if (n.contains(el) || el.contains(n)) continue;                           // never the target's own container
    if (isLeadForm(n)) continue;                                              // a lead form, not a banner
    if (!WORDS.test(n.innerText || '')) continue;                            // cookie / privacy / consent / tracking wording
    const ctl = [...n.querySelectorAll('button, [role=button], a, input[type=button], input[type=submit]')].filter(vis);
    if (!ctl.length) continue;
    found.push({n, b, ctl});
  }
  const top = found.filter(m => !found.some(o => o !== m && o.n.contains(m.n)));  // outermost container only
  const r = el.getBoundingClientRect();
  let box = r;
  if (mode === 'overlap') {  // the form's own box: its nearest fixed / dialog ancestor, else the element itself
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      if (getComputedStyle(a).position === 'fixed' || a.matches('dialog, [role=dialog], [aria-modal=true]')) { box = a.getBoundingClientRect(); break; }
    }
  }
  const hit = m => {
    if (mode === 'covering') { const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return !!t && m.n.contains(t); }
    return !(m.b.right <= box.left || m.b.left >= box.right || m.b.bottom <= box.top || m.b.top >= box.bottom);
  };
  const m = top.find(hit);
  if (!m) return {found: false, banners_on_page: top.length};
  const cls = (m.n.className && m.n.className.toString().split(/\\s+/)[0]) || '';
  const hint = m.n.tagName.toLowerCase() + (m.n.id ? '#' + m.n.id : '') + (cls ? '.' + cls : '') + ' (' + getComputedStyle(m.n).position + ')';
  const controls = m.ctl.map((c, i) => {
    c.setAttribute('data-leadbot-consent', i);
    const h = c.tagName === 'A' ? (c.getAttribute('href') || '') : '';
    const navigates = c.tagName === 'A' && h !== '' && !h.startsWith('#') && !h.toLowerCase().startsWith('javascript') && new URL(c.href, location.href).href.split('#')[0] !== location.href.split('#')[0];
    return {n: i, text: (c.innerText || c.value || '').trim().slice(0, 60), aria: (c.getAttribute('aria-label') || c.getAttribute('title') || '').trim().slice(0, 40), navigates};
  });
  return {found: true, hint, controls, snippet: (m.n.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 100)};
}"""


def _click_banner_control(page: Page, n: int) -> None:
    """THE banner click. Not the submit click."""
    page.locator(f'[data-leadbot-consent="{n}"]').first.click(timeout=2500)


BANNER_GONE_MAX_S = 2.0
BANNER_GONE_POLL_MS = 150


def _wait_banner_gone(page: Page, h: Any, mode: str) -> None:
    """Condition wait after the banner click (was a fixed 500 ms): poll the same structural check until no banner covers
    the target any more (a fade-out animation still covers it for a moment), at most BANNER_GONE_MAX_S."""
    deadline = time.time() + BANNER_GONE_MAX_S
    while True:
        page.wait_for_timeout(BANNER_GONE_POLL_MS)
        try:
            if not page.main_frame.evaluate(_BANNER_JS, [_anchor(page, h), mode]).get("found"):
                return
        except Exception:  # navigated / detached: nothing left to wait for here
            return
        if time.time() >= deadline:
            return


@timed_fn("consent.banner")
def dismiss_banner(page: Page, target: Locator, log: Any, when: str, mode: str = "covering") -> dict[str, Any]:
    """Look for a consent banner that covers `target` (mode 'covering') or overlaps the form box around it (mode 'overlap')
    and click its most privacy-preserving control. Returns {found, dismissed, ...}; every banner met is logged in EVENTS."""
    out: dict[str, Any] = {"found": False, "dismissed": False}
    try:
        h = target.element_handle(timeout=2000)
        if h is None:
            return out
        info = page.main_frame.evaluate(_BANNER_JS, [_anchor(page, h), mode])
    except Exception as e:
        log.info("consent-banner: check failed (%s): %s", type(e).__name__, str(e)[:120])
        return out
    if not info.get("found"):
        return out
    seen = [_label(c) or "(no label)" for c in info["controls"]]
    ev = {"when": when, "mode": mode, "appeared": "before_or_at_form_open" if when == "pre-fill" else "after_form_open",
          "container": info["hint"], "text": info["snippet"], "seen": seen, "dismissed": False, "control": None, "rank": None,
          "at_s": round(time.time() - _t0, 1), "url": page.url.split("?")[0]}
    EVENTS.append(ev)
    out.update(found=True, seen=seen, event=ev)
    log.info("consent-banner (%s, %s): %s covers the target; controls: %s", when, ev["appeared"], info["hint"], seen)
    pick = pick_control(info["controls"])
    if not pick:
        log.info("consent-banner: no privacy-preserving control (deny/reject/necessary-only/close) among %s; clicking nothing", seen)
        return out
    ctl, rank = pick
    before = page.url
    try:
        _click_banner_control(page, ctl["n"])
        _wait_banner_gone(page, h, mode)
    except Exception as e:
        ev["error"] = f"click failed: {type(e).__name__}"
        log.info("consent-banner: click on %r failed: %s", _label(ctl), type(e).__name__)
        return out
    if page.url.split("#")[0] != before.split("#")[0]:
        log.info("consent-banner: click changed the URL to %s; going back", page.url)
        page.go_back(wait_until="domcontentloaded")
    ev.update(dismissed=True, control=_label(ctl), rank=rank)
    out.update(dismissed=True, control=_label(ctl), rank=rank)
    log.info("consent-banner: clicked %r (%s)", _label(ctl), rank)
    return out


def first_field_visible(form: dict) -> bool:
    try:
        first = next(f for f in form["group"]["fields"] if f["state"] == "ok")
        return form["frame"].locator(f'[data-leadbot-idx="{first["idx"]}"]').first.is_visible(timeout=1500)
    except Exception:
        return False


def form_intact(form: dict) -> tuple[bool, str]:
    """Is the form still open with every value we filled still in it? (read back, same rule as the original fill)"""
    from .form import _same

    if not first_field_visible(form):
        return False, "form is no longer open"
    for f in form.get("filled", []):
        if not f.get("ok") or "idx" not in f:
            continue
        try:
            got = form["frame"].locator(f'[data-leadbot-idx="{f["idx"]}"]').first.input_value(timeout=1500)
        except Exception:
            return False, f"{f['role']} field is gone"
        if not _same(f["role"], f["value"], got):
            return False, f"{f['role']} value was lost"
    for t in form.get("consent_ticked", []):
        if not t.get("checked"):
            continue
        try:
            if not form["frame"].locator(f'[data-leadbot-idx="{t["idx"]}"]').first.is_checked(timeout=1500):
                return False, "a ticked required consent box was unticked"
        except Exception:
            return False, "a ticked required consent box is gone"
    return True, "intact"


def ensure_form_intact(page: Page, form: dict, log: Any) -> tuple[bool, str]:
    """After a banner dismissal. Intact -> (True, 'intact'). Otherwise re-open and re-fill ONCE through the normal form path
    (find_form + fill_form), updating `form` in place. (False, why) if that fails: the caller must NOT click submit."""
    from .form import find_form, fill_form

    ok, why = form_intact(form)
    if ok:
        return True, "intact"
    log.info("consent-banner: form degraded after dismissal (%s); re-opening and re-filling once", why)
    zip_ = form.get("dealer_zip")
    found = find_form(page, log)
    new = found["form"]
    if not new:
        return False, f"{why}; the form could not be re-opened"
    res = fill_form(page, new, zip_, log)
    if res["required_skipped"] or not all(x["ok"] for x in res["filled"]):
        return False, f"{why}; re-fill failed ({[x['reason'] for x in res['required_skipped']][:2] or 'readback mismatch'})"
    form.clear()
    form.update({**new, "filled": res["filled"], "dealer_zip": zip_, "consent_ticked": res["consent_ticked"]})
    log.info("consent-banner: form re-opened and re-filled")
    return True, "reopened+refilled"
