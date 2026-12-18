"""FORM stage: find the lead form on the VDP (inline / modal / iframe), fill it, read values back.

Never fills hidden or off-screen fields. Never submits (submit lives in a later stage).
"""
from __future__ import annotations

import re
import time
from typing import Any

from playwright.sync_api import Frame, Page

from . import budget, consent
from .dealer import extract_zip
from .models import StageResult
from . import overlays
from .overlays import ensure_clickable
from .timing import timed, timed_fn  # noqa: F401

LEAD = {"first_name": "Test", "last_name": "Lead", "full_name": "Test Lead",
        "phone": "847-654-3210", "email": "test@gmail.com"}
MESSAGE = "Test inquiry - please disregard."

# Order matters: first match wins (first/last before full name).
ROLE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("first_name", re.compile(r"\b(first ?name|fname|given ?name|first)\b")),
    ("last_name", re.compile(r"\b(last ?name|lname|surname|family ?name|last)\b")),
    ("email", re.compile(r"e ?-?mail")),
    ("phone", re.compile(r"\b(phone|mobile|cell|telephone|tel)\b")),
    ("zip", re.compile(r"\b(zip|postal)\b")),
    ("full_name", re.compile(r"(^|\b)(full ?name|your ?name|name)(\b|$)")),
    ("message", re.compile(r"\b(comments?|message|questions?|notes?|inquiry|additional|how can we help)\b")),
]
AUTOCOMPLETE = {"given-name": "first_name", "family-name": "last_name", "name": "full_name", "email": "email",
                "tel": "phone", "tel-national": "phone", "postal-code": "zip"}
HONEYPOT = re.compile(r"honey|(^|[_\- ])hp([_\- ]|$)|trap|leave.?(this)?.?blank|do.?not.?fill|bot.?field|^(website|url|fax)$", re.I)

TRIGGERS = [  # priority order: earlier = tried first. "Contact Us" is last (often just a phone panel).
    r"get (your |my )?e-?price", r"get this price|unlock|get (your |my )?(best |internet )?price",
    r"check availability|confirm availability", r"i.?m interested|i am interested", r"(request|get) (a )?(quote|pricing)",
    r"request (more )?info|ask (us )?a question|email us",
    # Stem tier: any short button whose text contains a lead-intent stem ("Get Today's Price", "See Offer").
    # Outside nav/header/footer, never a NEVER_CLICK control. Replaces adding phrases one by one.
    r"price|quote|availab|interest|offer",
    r"contact (us|the dealer)",
]
STEM_IDX = len(TRIGGERS) - 2
MAX_TRIGGER_TRIES = 5
LATE_WAIT_S = 12.0  # final poll: some sites show a lead popup on a timer (~10 s) after load

# Controls the trigger/fallback search must never click: account, favourites, tracking, site navigation.
NEVER_CLICK = (r"sign ?in|log ?in|log ?out|sign ?up|register|account|favou?rite|wish ?list|saved|garage|my (cars|vehicles)|"
               r"track|alert|watch|price (history|drop)|cart|compare|menu|search|payment|calculator|financ|trade|"
               r"pre-?owned|^(new|used|certified|inventory|home|more|filter)$")

def _norm(s: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s or "")
    return re.sub(r"[_\-\[\].:]+", " ", s).lower().strip()


def classify_field(f: dict[str, Any]) -> str:
    """Map raw field attributes to a role: first_name,last_name,full_name,email,phone,zip,message,
    select,checkbox,radio, or 'unknown'. Signals in order: autocomplete, type, name/id, placeholder,
    aria-label, label text."""
    tag, typ = f.get("tag", "input"), (f.get("type") or "text").lower()
    if tag == "select":
        return "select"
    if typ in ("checkbox", "radio"):
        return typ
    for tok in (f.get("autocomplete") or "").lower().split():
        if tok in AUTOCOMPLETE:
            return AUTOCOMPLETE[tok]
    if typ == "email":
        return "email"
    if typ == "tel":
        return "phone"
    for key in ("name", "id", "placeholder", "aria", "label"):
        text = _norm(f.get(key, ""))
        if not text:
            continue
        for role, rx in ROLE_RULES:
            if rx.search(text):
                return role
    return "message" if tag == "textarea" else "unknown"


def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


# Runs inside each frame. Groups visible+hidden fields by <form>; tags every field with data-leadbot-idx.
_SCAN_JS = """() => {
  const sx = scrollX, sy = scrollY, docW = Math.max(document.documentElement.scrollWidth, innerWidth);
  const DIALOG = 'dialog, [role=dialog], [role=alertdialog], [aria-modal=true], .modal';
  const state = el => {
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const s = getComputedStyle(n);
      if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) < 0.05 || n.hidden ||
          n.getAttribute('aria-hidden') === 'true') return 'css-hidden';
    }
    const r = el.getBoundingClientRect();
    if (r.width < 6 || r.height < 6) return 'zero-size';
    if (r.right + sx <= 0 || r.bottom + sy <= 0 || r.left + sx >= docW) return 'off-screen';
    return 'ok';
  };
  const label = el => {
    let t = [...(el.labels || [])].map(l => l.innerText).join(' ');
    const lb = el.getAttribute('aria-labelledby');
    if (lb) t += ' ' + lb.split(/\\s+/).map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
    if (!t.trim() && el.closest('label')) t = el.closest('label').innerText;
    if (!t.trim() && el.parentElement) { const l = el.parentElement.querySelector('label'); if (l) t = l.innerText; }
    return t.trim().slice(0, 80);
  };
  const ERR = /required|must (?:be )?(?:check|accept|agree|tick|select)|please (?:check|accept|agree|confirm|tick|select)|you (?:must|need to)|cannot be blank|is invalid/i;
  const ERR_SEL = '[role=alert], [aria-live], [class*=error], [class*=invalid], [class*=validation]';
  const errFor = el => {   // a VISIBLE validation message that names this box: linked to it, next to it, or quoting its label
    const ids = ((el.getAttribute('aria-describedby') || '') + ' ' + (el.getAttribute('aria-errormessage') || '')).split(/\\s+/).filter(Boolean);
    const near = ids.map(i => document.getElementById(i)).filter(Boolean);
    const box = el.closest('fieldset, li') || (el.parentElement && el.parentElement.parentElement);
    if (box) near.push(...box.querySelectorAll(ERR_SEL));
    for (const c of near) { const t = (c.innerText || '').trim(); if (t && t.length < 200 && ERR.test(t) && state(c) === 'ok') return t.slice(0, 120); }
    const lab = label(el).slice(0, 30).toLowerCase();
    if (lab.length >= 8) for (const c of (el.form || document.body).querySelectorAll(ERR_SEL)) {
      const t = (c.innerText || '').trim(); if (t && t.length < 300 && ERR.test(t) && t.toLowerCase().includes(lab) && state(c) === 'ok') return t.slice(0, 120); }
    return '';
  };
  const legendFor = el => { const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend'); return lg ? lg.innerText.trim().slice(0, 120) : ''; };
  const groups = new Map(); let idx = 0;
  const forms = [...document.forms];
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const type = (el.getAttribute('type') || (el.tagName === 'TEXTAREA' ? 'textarea' : 'text')).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'file'].includes(type)) continue;
    const f = el.form; const key = f ? 'f' + forms.indexOf(f) : 'none';
    if (!groups.has(key)) {
      const root = f || document.body;
      const btns = [...root.querySelectorAll('button, input[type=submit], [role=button]')]
        .filter(b => state(b) === 'ok').map(b => (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().slice(0, 40));
      let fixed = false; for (let n = root; n && n.nodeType === 1; n = n.parentElement) if (getComputedStyle(n).position === 'fixed') fixed = true;
      groups.set(key, {key, fields: [], buttons: btns, inDialog: !!root.closest(DIALOG), fixed, id: f ? (f.id || f.name || '') : ''});
    }
    const i = idx++; el.setAttribute('data-leadbot-idx', i);
    const cls = (el.className || '').toString();
    groups.get(key).fields.push({
      idx: i, tag: el.tagName.toLowerCase(), type, name: el.name || '', id: el.id || '', placeholder: el.placeholder || '',
      aria: el.getAttribute('aria-label') || '', autocomplete: el.getAttribute('autocomplete') || '', label: label(el),
      required: el.required || el.getAttribute('aria-required') === 'true' || /\\*/.test(label(el)) || /required/i.test(cls),
      value: el.value || '', checked: !!el.checked, reqAttr: !!(el.required || el.getAttribute('aria-required') === 'true'), state: state(el), cls: cls.slice(0, 60), tabindex: el.getAttribute('tabindex'),
      maxlength: el.maxLength > 0 ? el.maxLength : null,
      ...(type === 'checkbox' ? {reqHow: [el.required ? 'required-attribute' : '', el.getAttribute('aria-required') === 'true' ? 'aria-required' : ''].filter(Boolean),
          errText: errFor(el), legend: legendFor(el), labelFull: label(el) ? [...(el.labels || [])].map(l => l.innerText).join(' ').trim().slice(0, 200) || label(el) : ''} : {}),
    });
  }
  return [...groups.values()];
}"""

# Shared in-page helpers: `vis`, `anchors` (the vehicle title + price elements) and `dist` (px from an
# element to the nearest anchor), `navish` (menu/tab/dropdown-type controls).
_COMMON_JS = r"""
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 4 && r.height > 4 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const anchors = (() => { const out = []; document.querySelectorAll('h1').forEach(h => { if (vis(h)) out.push(h); });
    let n = 0; for (const e of document.querySelectorAll('body *')) { if (n >= 12) break; if (e.children.length) continue;
      const t = e.textContent || ''; if (t.length < 40 && /\$\s?\d[\d,]{2,}/.test(t) && vis(e) && !e.closest('nav, header, footer')) { out.push(e); n++; } }
    return out; })();
  const dist = e => { if (!anchors.length) return 1e9; const b = e.getBoundingClientRect(), cx = b.left + b.width / 2, cy = b.top + b.height / 2;
    return Math.min(...anchors.map(a => { const r = a.getBoundingClientRect(); return Math.hypot(cx - (r.left + r.width / 2), cy - (r.top + r.height / 2)); })); };
  const navish = e => !!e.closest('nav, [role=navigation], [role=menu], [role=menubar]') || ['true', 'menu', 'listbox', 'tree', 'grid'].includes(e.getAttribute('aria-haspopup'))
    || e.hasAttribute('aria-expanded') || ['tab', 'menuitem'].includes(e.getAttribute('role'));
"""

_TRIGGER_JS = "([pats, neverSrc, stemIdx]) => {" + _COMMON_JS + r"""
  const NEVER = new RegExp(neverSrc, 'i');
  document.querySelectorAll('[data-leadbot-trigger]').forEach(e => e.removeAttribute('data-leadbot-trigger'));
  const els = [...document.querySelectorAll('button, [role=button], input[type=button], a')].filter(vis).filter(a => {
    if (a.tagName !== 'A') return true;
    const h = a.getAttribute('href') || '';   // only anchors that do not navigate away
    return h === '' || h.startsWith('#') || h.startsWith('javascript') || a.hasAttribute('data-toggle') || a.hasAttribute('data-bs-toggle');
  });
  const out = [];
  pats.forEach((p, pi) => { const rx = new RegExp(p, 'i');
    for (const e of els) { const t = (e.innerText || e.value || e.getAttribute('aria-label') || '').trim();
      if (!t || t.length >= 60 || !rx.test(t) || NEVER.test(t) || e.hasAttribute('data-leadbot-trigger')) continue;
      if (pi === stemIdx && (navish(e) || e.closest('header, footer'))) continue;
      e.setAttribute('data-leadbot-trigger', out.length); out.push({n: out.length, text: t, pat: pi, dist: Math.round(dist(e))}); } });
  return out;
}"""

# Fallback when NO known trigger exists: non-navigating buttons within 700 px of the vehicle title/price
# block, nearest first, at most 3. Never menus/tabs/account/favourites/tracking controls.
_BUTTONS_JS = "(neverSrc) => {" + _COMMON_JS + r"""
  const NEVER = new RegExp(neverSrc, 'i');
  const SKIP = /close|cookie|chat|share|print|photo|video|direction|call|accept|reject|decline|deny|preferences|text us|espa|translate|test drive|apply|next|prev|less|show|hide|view|details|filter|sort|zoom|slide|gallery/i;
  document.querySelectorAll('[data-leadbot-trigger]').forEach(e => e.removeAttribute('data-leadbot-trigger'));
  const cands = [];
  for (const e of document.querySelectorAll('button, [role=button], input[type=button]')) {
    const b = e.getBoundingClientRect();
    if (b.width <= 40 || b.height <= 20 || !vis(e) || e.closest('nav, header, footer') || navish(e)) continue;
    const t = (e.innerText || e.value || e.getAttribute('aria-label') || '').trim();
    if (t.length < 3 || t.length > 40 || SKIP.test(t) || NEVER.test(t) || e.getAttribute('type') === 'submit') continue;
    const d = dist(e); if (d > 700) continue;
    cands.push({e, t, d});
  }
  cands.sort((a, b) => a.d - b.d);
  return cands.slice(0, 3).map(({e, t, d}, i) => { e.setAttribute('data-leadbot-trigger', i); return {n: i, text: t, pat: 99, dist: Math.round(d)}; });
}"""


@timed_fn("form.scan")
def scan_frames(page: Page, require_contact: bool = True) -> list[dict]:
    """All field groups across the page and its iframes, scored; best first."""
    found: list[dict] = []
    for fr in page.frames:
        try:
            groups = fr.evaluate(_SCAN_JS)
        except Exception:
            continue
        for g in groups:
            roles = []
            for f in g["fields"]:
                f["role"] = classify_field(f)
                f["honeypot"] = bool(HONEYPOT.search(f["name"] or "") or HONEYPOT.search(f["id"] or "")
                                     or HONEYPOT.search(f["label"] or "") or HONEYPOT.search(f["cls"] or ""))
                if f["state"] == "ok" and not f["honeypot"]:
                    roles.append(f["role"])
            if require_contact and ("email" not in roles or "phone" not in roles):
                continue
            btn = " ".join(g["buttons"]).lower()
            score = 2 * ("first_name" in roles) + 2 * ("last_name" in roles) + ("full_name" in roles) + ("message" in roles)
            score += 3 * bool(re.search(r"submit|send|check|quote|price|request|contact|availability|get", btn))
            score -= 5 * bool(re.search(r"subscribe|newsletter|sign in|log ?in|search", btn))
            score += 1 * (g["inDialog"] or g["fixed"])
            found.append({"frame": fr, "group": g, "score": score})
    return sorted(found, key=lambda x: -x["score"])


def _popup(c: dict) -> bool:
    g = c["group"]
    return bool(g["inDialog"] or g["fixed"])


def _gkey(c: dict) -> tuple:
    return (c["frame"].url, tuple((f["name"], f["id"], f["label"]) for f in c["group"]["fields"]))


def _new_form(cands: list[dict], pre_keys: set) -> dict | None:
    new = [c for c in cands if _gkey(c) not in pre_keys]
    return new[0] if new else None


@timed_fn("form.trigger_click")
def _click_trigger(page: Page, loc: Any, log: Any) -> str | None:
    """Click; on failure re-run the overlay handler (dismisses floating widgets) and retry once.
    Returns None on success, else the error class name."""
    try:
        loc.click(timeout=4000)
        return None
    except Exception as e:
        first = type(e).__name__
    if ensure_clickable(page, loc, log):
        try:
            loc.click(timeout=3000)
            return None
        except Exception as e2:
            return type(e2).__name__
    return first


TRIGGER_WAIT_S = 2.5       # after a trigger click: how long a new form may take to appear (was one scan after a fixed 2 s)
TRIGGER_WAIT_ERR_S = 1.0   # after a click that errored (was one scan after a fixed 1 s)
TRIGGER_MIN_S = 2.0        # a NEW form is used no sooner than this after the click: its scripts (input masks) need the time.
                           # Measured: Courtesy's phone mask scrambled the number ("(476) 543-2108") when filled 0.5 s after
                           # its modal opened; with 2 s it reads back correctly.
TRIGGER_POLL_MS = 250


def _wait_new_form(page: Page, pre_keys: set, seconds: float) -> dict | None:
    """Condition wait after a trigger click: scan every TRIGGER_POLL_MS; return the new form once the SAME form is found on
    two scans in a row (not half-built while animating in or re-rendering) and TRIGGER_MIN_S has passed (its scripts are
    ready). Last scan at the deadline. None if no new form appeared. Compared with the old fixed 2 s + one scan, this also
    finds a form that takes 2-2.5 s to appear."""
    t0 = time.time()
    deadline = t0 + max(seconds, 0.0)
    min_until = t0 + min(TRIGGER_MIN_S, seconds)
    prev = None
    while True:
        budget.check("form")
        c = _new_form(scan_frames(page), pre_keys)
        if c is not None and prev is not None and _gkey(c) == _gkey(prev) and time.time() >= min_until:
            return c
        if time.time() >= deadline:
            return c
        prev = c
        page.wait_for_timeout(TRIGGER_POLL_MS)


@timed_fn("form.late_poll")
def _poll_scan(page: Page, seconds: float) -> list[dict]:
    """Scan now and every 500 ms for up to `seconds` (timer-driven popups appear late)."""
    deadline = time.time() + seconds
    while True:
        budget.check("form")
        cands = scan_frames(page)
        if cands or time.time() >= deadline:
            return cands
        page.wait_for_timeout(500)


def find_form(page: Page, log: Any, late_wait_s: float = LATE_WAIT_S) -> dict:
    """Find an email+phone lead form.

    1. Already-visible forms. An inline (non-popup) form wins at once. Popup/modal-only forms found
       up front may be promos, so they are kept in reserve.
    2. Known 'open the form' triggers (priority order, stem tier, Contact Us last), one at a time, with a
       re-scan after EVERY click (also when the click errored). A form that was not there before the
       click (the vehicle's own form) beats the reserved popup.
    3. Reserved popup, if any.
    4. If no known trigger exists: up to 3 non-navigating buttons nearest the vehicle title/price block.
    5. Final delayed poll (`late_wait_s`) for timer-driven popups.
    Returns {form|None, tries, preexisting_popup_forms}; form["origin"] says which path produced it.
    """
    tries: list[dict] = []

    def out(c: dict | None, origin: str = "", trigger: str | None = None, popups: int = 0) -> dict:
        return {"form": {**c, "trigger": trigger, "origin": origin} if c else None, "tries": tries,
                "preexisting_popup_forms": popups}

    cands = scan_frames(page)
    inline = [c for c in cands if not _popup(c)]
    if inline:
        return out(inline[0], "preexisting-inline", popups=len(cands) - len(inline))
    pre_keys = {_gkey(c) for c in cands}
    n_pop = len(cands)
    done: set[str] = set()
    fallback = False
    for i in range(MAX_TRIGGER_TRIES):
        budget.check("form")
        try:
            trig = page.evaluate(_TRIGGER_JS, [TRIGGERS, NEVER_CLICK, STEM_IDX])
            if i == 0 and not trig:
                if cands:  # no known trigger but a popup form is already open: use it, click nothing
                    break
                fallback = True
            if fallback:
                trig = page.evaluate(_BUTTONS_JS, NEVER_CLICK)
        except Exception:
            break
        trig = sorted([t for t in trig if t["text"].lower() not in done], key=lambda x: (x["pat"], x["dist"]))
        if not trig:
            break
        t = trig[0]
        done.add(t["text"].lower())
        rec = {"text": t["text"], "kind": "fallback-button" if fallback else "known", "clickable": None,
               "form_found": False, "dist_to_price_block": t["dist"]}
        tries.append(rec)
        loc = page.locator(f'[data-leadbot-trigger="{t["n"]}"]')
        rec["clickable"] = ensure_clickable(page, loc, log)
        if not rec["clickable"]:
            log.info("form: trigger %r not clickable", t["text"])
            continue
        err = _click_trigger(page, loc, log)
        if err:
            rec["click_error"] = err
        with timed("form.trigger_wait"):
            c = _wait_new_form(page, pre_keys, TRIGGER_WAIT_ERR_S if err else TRIGGER_WAIT_S)  # re-scan after every click, errored or not
        log.info("form: clicked trigger %r%s", t["text"], f" (error {err})" if err else "")
        if c:
            rec["form_found"] = True
            return out(c, "fallback-button" if fallback else "trigger", t["text"], n_pop)
    if cands:
        still = [c for c in scan_frames(page) if _gkey(c) in pre_keys]
        if still:
            log.info("form: using pre-existing popup form (no vehicle form found)")
            return out(still[0], "preexisting-popup", popups=n_pop)
    late = _poll_scan(page, late_wait_s) if late_wait_s > 0 else []
    if late:
        log.info("form: form appeared late (timer-driven popup)")
        return out(late[0], "delayed-appearance", popups=n_pop)
    return out(None, popups=n_pop)


# Required-consent checkboxes. A box is ticked only when it is REQUIRED (required attribute, aria-required, or named in a
# visible validation error) AND its wording is consent / terms / privacy / acknowledgement. Optional boxes are never ticked,
# whatever they say (marketing, SMS, newsletters...). A box that only looks required (an asterisk, a class name) is not ticked
# and still blocks the form, as before.
CONSENT_WORDING = re.compile(r"\b(agree\w*|consent\w*|terms|conditions|privacy|acknowledg\w*|understand\w*|have read|accept)\b", re.I)
COMMS_WORDING = re.compile(r"\b(sms|text messages?|texts?|marketing|promotion\w*|newsletters?|offers?|communications?|e-?mails?|calls?|"
                           r"autodial\w*|mobile|contacted)\b", re.I)


# Evaluated on ONE checkbox right before the tick decision (after the text fields are filled): sites add required markers by
# script after the form opens, and the browser's validity state only reflects them once they exist. Markers, in the words
# recorded in required_by: required-attribute, aria-required, invalid-state (:invalid / validity.valueMissing),
# asterisk-or-required-text (label, legend, or a small marker element next to the box), validation-error (visible message).
# TEXT markers (an asterisk or "required" in the label, legend or a small element next to the box). One definition for the page
# (injected into _RECHECK_JS) and for Python (`text_marker`, used by tests and by the audit of recorded runs).
# A label that says the field is NOT required or is optional ("my consent is not required for purchase", "(optional)",
# "not mandatory") has no text marker at all: a trailing "*" there is a footnote, not a required marker.
REQUIRED_TEXT_RX = r"\*|\(required\)|\brequired\b"
OPTIONAL_TEXT_RX = (r"\boptional\b|\bnon-?(?:required|mandatory)\b|"
                    r"\b(?:not|no|never|isn't|aren't|n't)\b[^.;]{0,40}?\b(?:required|mandatory|compulsory|necessary)\b")


def text_marker(*texts: str) -> bool:
    """True if the texts carry a real required marker: an asterisk / "(required)" / "required", and none of the texts says the
    field is optional or that something is not required."""
    joined = " ".join(t for t in texts if t)
    if re.search(OPTIONAL_TEXT_RX, joined, re.I):
        return False
    return bool(re.search(REQUIRED_TEXT_RX, joined, re.I))


_RECHECK_JS = r"""(el, [MARK_SRC, OPT_SRC]) => {
  const how = [];
  if (el.required) how.push('required-attribute');
  if (el.getAttribute('aria-required') === 'true') how.push('aria-required');
  try { if (!el.checked && (el.matches(':invalid') || (el.validity && el.validity.valueMissing))) how.push('invalid-state'); } catch (e) {}
  const lab = [...(el.labels || [])].map(l => l.innerText).join(' ') || (el.closest('label') ? el.closest('label').innerText : '');
  const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend') ? fs.querySelector('legend').innerText : '';
  const MARK = new RegExp(MARK_SRC, 'i'), OPT = new RegExp(OPT_SRC, 'i');
  const own = [lab, lg, el.getAttribute('aria-label') || ''];
  const near = [];   // small elements in the box's OWN field wrapper: "*", "(required)", "(optional)"
  for (let n = el.parentElement, up = 0; n && up < 3; up++, n = n.parentElement) {
    if (n.querySelectorAll('input, select, textarea').length > 1 || (n.innerText || '').length > 400) break;   // another field: not ours
    for (const c of n.querySelectorAll('*')) {
      if (c.children.length) continue;
      const t = (c.textContent || '').trim();
      if (t && t.length <= 14) near.push(t);
    }
  }
  const optional = [...own, ...near].some(t => OPT.test(t));
  const mark = !optional && (own.some(t => MARK.test(t)) || near.some(t => MARK.test(t)));
  if (mark) how.push('asterisk-or-required-text');
  return how;
}"""


def judge_checkbox(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """-> (decision, record). decision: 'tick' | 'required-not-consent' | 'not-strictly-required'. The record says what the
    box said and how it was judged required (evidence for result.json / form_info)."""
    required_by = list(f.get("reqHow") or [])
    for h in f.get("reqHowLate") or []:
        if h not in required_by:
            required_by.append(h)
    if f.get("errText"):
        required_by.append(f"validation-error: {f['errText']}")
    label = f.get("labelFull") or f.get("label") or ""
    legend = f.get("legend") or ""
    m = CONSENT_WORDING.search(label) or CONSENT_WORDING.search(legend)
    rec = {"label": (label or legend or f.get("name") or "")[:200], "legend": legend[:120], "required_by": required_by,
           "wording": m.group(0).lower() if m else None,
           "also_mentions": sorted({w.lower() for w in COMMS_WORDING.findall(label + " " + legend)})[:8]}
    if not required_by:
        return "not-strictly-required", rec
    if not m:
        return "required-not-consent", rec
    return "tick", rec


def _desc(f: dict) -> str:
    return f["label"] or f["placeholder"] or f["name"] or f["id"] or f["aria"] or f["type"]


def _judge_boxes(fr: Frame, cands: list[dict]) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """Re-read each candidate checkbox's required markers NOW (a site may add them by script after the form opens) and judge it.
    -> (to_tick, skipped, required_skipped)."""
    to_tick: list[tuple[dict, dict]] = []
    skipped: list[dict] = []
    required_skipped: list[dict] = []
    for f in cands:
        base = {"role": "checkbox", "field": _desc(f)[:50], "name": f["name"] or f["id"]}
        loc = fr.locator(f'[data-leadbot-idx="{f["idx"]}"]')
        try:
            f["reqHowLate"] = loc.evaluate(_RECHECK_JS, [REQUIRED_TEXT_RX, OPTIONAL_TEXT_RX], timeout=2000)
            f["errText"] = f.get("errText") or loc.evaluate(
                "el => { const n = el.closest('fieldset, li') || (el.parentElement && el.parentElement.parentElement); "
                "const e = n && [...n.querySelectorAll('[role=alert], [aria-live], [class*=error], [class*=invalid], [class*=validation]')]"
                ".find(c => c.offsetParent && /required|must|please|invalid/i.test(c.innerText || '')); return e ? e.innerText.trim().slice(0, 120) : ''; }",
                timeout=2000)
        except Exception:
            f["reqHowLate"] = []
        decision, rec = judge_checkbox(f)
        if decision == "tick":
            to_tick.append((f, rec))
            continue
        skipped.append({**base, "idx": f["idx"], "reason": "not-filled-checkbox", "required": f["required"]})
        if decision == "required-not-consent":
            required_skipped.append({**base, "reason": "required-checkbox-not-consent-wording", "required_by": rec["required_by"]})
        elif f["required"]:  # looks required (class) but no marker above: not ticked, still blocks
            required_skipped.append({**base, "reason": "required-checkbox-not-fillable"})
    return to_tick, skipped, required_skipped


def _tick_boxes(page: Page, fr: Frame, to_tick: list[tuple[dict, dict]], log: Any, stage: str = "fill") -> tuple[list[dict], list[dict]]:
    """Tick each judged box and read it back. -> (records for consent_ticked, required_skipped entries for boxes that stayed unticked)."""
    ticked: list[dict] = []
    required_skipped: list[dict] = []
    for f, rec in to_tick:
        info = {"role": "checkbox", "field": _desc(f)[:50], "name": f["name"] or f["id"], "idx": f["idx"]}
        rec.update(name=info["name"], idx=f["idx"], checked=False, stage=stage)
        loc = fr.locator(f'[data-leadbot-idx="{f["idx"]}"]')
        if not ensure_clickable(page, loc, log):
            rec["error"] = "not-clickable-covered"
        else:
            try:
                loc.check(timeout=3000)
                rec["checked"] = loc.is_checked(timeout=2000)
            except Exception as e:
                rec["error"] = type(e).__name__
        ticked.append(rec)
        log.info("form: required %s box %r (required by %s) ticked=%s [%s]", rec["wording"], rec["label"][:70], rec["required_by"], rec["checked"], stage)
        if not rec["checked"]:
            required_skipped.append({**info, "reason": "required-consent-box-not-ticked", "required_by": rec["required_by"]})
    return ticked, required_skipped


def final_consent_check(page: Page, form: dict, log: Any) -> tuple[bool, str]:
    """Right before the submit click: one more look at every visible, still-unticked checkbox of the form (a site may add
    its required marker late, as Fair Oaks did in 1 of 3 dry runs). Same rules as the fill: a REQUIRED box with consent /
    terms / privacy / acknowledgement wording is ticked and recorded (stage "pre-submit"); optional boxes are never ticked;
    a required box with other wording, or one that cannot be ticked, means (False, why): do not click. -> (ok, why)."""
    fr: Frame = form["frame"]
    cands = []
    for f in form["group"]["fields"]:
        if f["role"] != "checkbox" or f["honeypot"] or f["state"] != "ok":   # hidden / off-screen boxes are never touched
            continue
        loc = fr.locator(f'[data-leadbot-idx="{f["idx"]}"]')
        try:
            if loc.is_visible(timeout=1500) and not loc.is_checked(timeout=1500):
                cands.append(f)
        except Exception:
            continue
    if not cands:
        return True, "no unticked visible checkbox"
    to_tick, _, required_skipped = _judge_boxes(fr, cands)
    ticked, rs2 = _tick_boxes(page, fr, to_tick, log, stage="pre-submit")
    form.setdefault("consent_ticked", []).extend(ticked)   # the same list the FORM stage detail / result.json hold
    blocked = required_skipped + rs2
    if blocked:
        return False, "; ".join(f'{b["reason"]}: {b["field"]}' for b in blocked)[:150]
    return True, f"{len(ticked)} required consent box(es) ticked" if ticked else "no required checkbox"


@timed_fn("form.fill")
def fill_form(page: Page, form: dict, dealer_zip: str | None, log: Any) -> dict:
    fr: Frame = form["frame"]
    filled, skipped, required_skipped = [], [], []
    want = dict(LEAD)
    fields = form["group"]["fields"]
    has_split = any(f["role"] == "first_name" and f["state"] == "ok" for f in fields)
    # Checkboxes: a visible, REQUIRED box with consent/terms/privacy/acknowledgement wording is ticked (judge_checkbox); every
    # other required box is reported as required-but-unfillable. Hidden/off-screen boxes are never touched. Radios: never.
    radios: dict[str, list[dict]] = {}
    to_tick: list[tuple[dict, dict]] = []
    cands: list[dict] = []
    for f in fields:
        if f["honeypot"] or f["role"] not in ("checkbox", "radio"):
            continue
        base = {"role": f["role"], "field": _desc(f)[:50], "name": f["name"] or f["id"]}
        if f["role"] == "radio":
            radios.setdefault(f["name"] or f["id"], []).append(f)
            continue
        if f["checked"]:
            continue
        if f["state"] == "ok":
            cands.append(f)  # decided below, AFTER the text fields are filled (required markers may be added by script)
        elif f["reqAttr"]:
            required_skipped.append({**base, "reason": "required-checkbox-not-fillable"})
    for name, grp in radios.items():
        pre = [g for g in grp if g["checked"]]
        if pre:
            skipped.append({"role": "radio", "field": name, "name": name, "reason": f"preselected-by-site:{_desc(pre[0])[:20]}", "required": True})
        elif any(g["reqAttr"] or (g["required"] and g["state"] == "ok") for g in grp):
            required_skipped.append({"role": "radio", "field": name, "name": name, "reason": "required-radio-not-fillable"})
    for f in fields:
        info = {"role": f["role"], "field": _desc(f)[:50], "name": f["name"] or f["id"], "idx": f["idx"]}
        role = f["role"]

        def skip(reason: str) -> None:
            skipped.append({**info, "reason": reason, "required": f["required"]})
            if f["required"] and f["state"] == "ok" and not f["honeypot"]:
                required_skipped.append({**info, "reason": reason})

        if role in ("checkbox", "radio"):
            if f["state"] == "ok" and not f["honeypot"] and role == "radio":
                skipped.append({**info, "reason": f"not-filled-{role}", "required": f["required"]})
            continue
        if f["state"] != "ok":
            skipped.append({**info, "reason": f"not-visible:{f['state']}", "required": False})
            continue
        if f["honeypot"]:
            skipped.append({**info, "reason": "honeypot-pattern", "required": False})
            continue
        if role == "full_name" and has_split:
            skip("full_name-redundant")
            continue
        if role in ("first_name", "last_name", "full_name", "email", "phone"):
            value = want[role]
        elif role == "zip":
            if not f["required"]:
                skip("zip-optional")
                continue
            if not dealer_zip:
                skip("zip-required-but-dealer-zip-unknown")
                continue
            value = dealer_zip
        elif role == "message":
            if not f["required"]:
                skip("message-optional")
                continue
            if f["value"].strip():
                filled.append({**info, "value": MESSAGE, "readback": f["value"], "ok": True, "note": "prefilled-by-site"})
                continue
            value = MESSAGE
        else:
            skip(f"unhandled-{role}")
            continue
        loc = fr.locator(f'[data-leadbot-idx="{f["idx"]}"]')
        if not ensure_clickable(page, loc, log):
            # A consent banner can appear (or finish fading in) after the form opened. Run the banner step once more,
            # then retry THIS fill once. A fill retry only: the submit click is untouched.
            covered_by = dict(overlays.LAST_COVER)
            ban = consent.dismiss_banner(page, loc, log, "fill-retry", "covering")
            if ban.get("dismissed"):
                page.wait_for_timeout(300)
            if not (ban.get("dismissed") and ensure_clickable(page, loc, log)):
                log.info("fill: %s still covered by %s text=%r after banner retry (banner found=%s dismissed=%s)", role,
                         covered_by.get("by") or overlays.LAST_COVER.get("by"), covered_by.get("text") or overlays.LAST_COVER.get("text"),
                         ban.get("found"), ban.get("dismissed"))
                skip("not-clickable-covered")
                continue
            log.info("fill: %s was covered; banner dismissed, retrying the fill", role)
        ok, back = False, ""
        try:
            loc.fill(value, timeout=3000)
            back = loc.input_value(timeout=2000)
            ok = _same(role, value, back)
            if not ok:  # masked/handled inputs: type it key by key once
                loc.fill("", timeout=2000)
                loc.press_sequentially(value, delay=40)
                back = loc.input_value(timeout=2000)
                ok = _same(role, value, back)
        except Exception as e:
            back = f"error:{type(e).__name__}"
        filled.append({**info, "value": value, "readback": back, "ok": ok})
        log.info("form: %s -> %r readback=%r ok=%s", role, value, back, ok)
        if not ok:
            required_skipped.append({**info, "reason": "readback-mismatch"})
    to_tick, sk, rs = _judge_boxes(fr, cands)
    skipped += sk
    required_skipped += rs
    ticked, rs2 = _tick_boxes(page, fr, to_tick, log)   # as a person would: after the text fields
    required_skipped += rs2
    return {"filled": filled, "skipped": skipped, "required_skipped": required_skipped, "consent_ticked": ticked}


def _same(role: str, want: str, got: str) -> bool:
    return digits(want) == digits(got) if role in ("phone", "zip") else want.strip().lower() == (got or "").strip().lower()


NEXT_RX = re.compile(r"^(continue|next|proceed|next step)\b", re.I)
FINAL_RX = re.compile(r"submit|send|check availability|confirm|get .*price|request|schedule|unlock|e-?price|contact", re.I)


def multi_step_button(buttons: list[str]) -> str | None:
    """'Continue'/'Next' button text if the form offers no final-looking submit button, else None."""
    if any(FINAL_RX.search(b) for b in buttons):
        return None
    return next((b for b in buttons if NEXT_RX.search(b)), None)


def _visible_sigs(page: Page, frame: Frame) -> set[tuple]:
    sigs = set()
    for g in frame.evaluate(_SCAN_JS):
        for f in g["fields"]:
            if f["state"] == "ok" and not HONEYPOT.search(f"{f['name']} {f['id']} {f['label']} {f['cls']}"):
                sigs.add((f["tag"], f["type"], f["name"], f["id"], f["label"]))
    return sigs


def advance_if_safe(page: Page, form: dict, button_text: str, log: Any, *, live: bool = False) -> dict:
    """LIVE-PATH helper (Stage 3): click Continue/Next only if the next step stays on the same page/frame
    and shows NO new fields. Otherwise report MULTI_STEP and let the caller fail with FAILED_FORM.
    Returns {"ok": bool, "reason": str, "new_fields": [...]}.
    Clicking Continue can transmit a partial lead, so this refuses to run outside --live."""
    if not live:
        raise RuntimeError("advance_if_safe is live-only: a dry run never clicks Continue/Next")
    fr: Frame = form["frame"]
    before = _visible_sigs(page, fr)
    url = page.url.split("#")[0]
    btn = fr.get_by_role("button", name=re.compile(re.escape(button_text), re.I)).first
    if not ensure_clickable(page, btn, log):
        return {"ok": False, "reason": "MULTI_STEP: continue-not-clickable", "new_fields": []}
    btn.click(timeout=4000)
    page.wait_for_timeout(1500)
    if page.url.split("#")[0] != url:
        return {"ok": False, "reason": "MULTI_STEP: navigated-away", "new_fields": []}
    try:
        after = _visible_sigs(page, fr)
    except Exception:
        return {"ok": False, "reason": "MULTI_STEP: left-frame", "new_fields": []}
    new = sorted(after - before)
    if new:
        return {"ok": False, "reason": "MULTI_STEP: new-fields", "new_fields": [list(n) for n in new]}
    return {"ok": True, "reason": "OK", "new_fields": []}


# In the form's frame: the heading nearest the form, a "YEAR Make Model" line near it, and hidden VIN-like values.
_DESCRIBE_JS = r"""(idx) => {
  const el = document.querySelector(`[data-leadbot-idx="${idx}"]`); if (!el) return null;
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const root = el.form || el.closest('form') || el.parentElement;
  let heading = '';
  for (let n = root, d = 0; n && d < 7 && !heading; n = n.parentElement, d++) {
    const h = [...n.querySelectorAll('h1, h2, h3, h4, h5, legend, [role=heading], [class*=title], [class*=heading]')].filter(vis)
      .map(x => (x.innerText || '').trim().replace(/\s+/g, ' ')).find(t => t && t.length < 120);
    if (h) heading = h;
  }
  let near = '';
  const YMM = /\b(19|20)\d\d\s+[A-Z][A-Za-z-]+(?:\s+[A-Za-z0-9-]+){0,3}/;
  for (let n = root, d = 0; n && n !== document.body && d < 8 && !near; n = n.parentElement, d++) {
    const m = ((n.innerText || '').slice(0, 1500).match(YMM)); if (m) near = m[0].trim().slice(0, 100);
  }
  const hidden = [...root.querySelectorAll('input[type=hidden]')].map(i => i.value || '').filter(v => /^[A-HJ-NPR-Z0-9]{17}$/i.test(v.trim()));
  return {heading, near, hidden_vins: hidden};
}"""


def form_kind(info: dict, vehicle: dict | None, frame_url: str = "") -> dict:
    """Is the filled form tied to the vehicle page's vehicle? 'vehicle' when its own markup carries the vehicle's
    VIN (hidden field or frame URL) or shows the vehicle's year+make near the form; otherwise 'generic'
    (e.g. a dealership-wide offers form). Pure: tested without a browser."""
    vehicle = vehicle or {}
    vin = (vehicle.get("vin") or "").upper()
    evidence: list[str] = []
    vins_seen = {v.upper() for v in info.get("hidden_vins", [])}
    url_vins = set(re.findall(r"(?<![A-Za-z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])", frame_url.upper()))
    if vin and (vin in vins_seen or vin in url_vins):
        evidence.append("vin-matches-vehicle")
    elif (vins_seen or url_vins) and vin:
        evidence.append("form-carries-a-different-vin")
    ym = re.search(r"\b((?:19|20)\d\d)\s+([A-Za-z-]+)", vehicle.get("title", ""))
    near = (info.get("near") or "") + " " + (info.get("heading") or "")
    if ym and ym.group(1) in near and ym.group(2).lower() in near.lower():
        evidence.append("vehicle-year-make-near-form")
    return {"form_kind": "vehicle" if any(e in ("vin-matches-vehicle", "vehicle-year-make-near-form") for e in evidence) else "generic",
            "tie_evidence": evidence}


def clean_heading(h: str) -> str:
    """Strip a trailing close-button label that innerText glues onto a modal heading ("Unlock Price close" -> "Unlock Price")."""
    return re.sub(r"\s*[\s\u00d7\u2715\u2716]\s*(close|x)?$", "", re.sub(r"\s+(close|dismiss|x|\u00d7)$", "", (h or "").strip(), flags=re.I), flags=re.I).strip()


def describe_form(form: dict, vehicle: dict | None) -> dict:
    """Label/heading of the filled form, the vehicle title near it, and whether it is tied to the vehicle."""
    fr: Frame = form["frame"]
    info: dict = {}
    try:
        first = next(f for f in form["group"]["fields"] if f["state"] == "ok")
        info = fr.evaluate(_DESCRIBE_JS, first["idx"]) or {}
    except Exception:
        pass
    return {"form_heading": clean_heading(info.get("heading", "")), "vehicle_title_near_form": info.get("near", ""),
            "page_vehicle_title": (vehicle or {}).get("title", ""), **form_kind(info, vehicle, fr.url)}


def form_mode(form: dict, page: Page) -> str:
    if form["frame"] != page.main_frame:
        return "iframe"
    g = form["group"]
    return "modal" if g["inDialog"] or g["fixed"] else "inline"


def find_and_fill(page: Page, ev, dealer_zip: str | None, vehicle: dict | None = None,
                  keep: dict | None = None) -> StageResult:
    t0 = time.time()
    log = ev.log

    def result(ok: bool, reason: str, **detail: Any) -> StageResult:
        return StageResult("FORM", ok, reason, detail, None, round(time.time() - t0, 2), ev.screenshot(page, "form"))

    zip_src = "homepage" if dealer_zip else None
    if not dealer_zip:
        dealer_zip, zip_src = extract_zip(page)
    found = find_form(page, log)
    form = found["form"]
    if not form:
        return result(False, "NO_FORM_FOUND", dealer_zip=dealer_zip, trigger_tries=found["tries"])
    # Consent banners can appear late and sit on top of the form. Same check as before submit; a dismissal that closes the
    # modal sends us back through the normal form path once.
    first = next((x for x in form["group"]["fields"] if x["state"] == "ok"), None)
    if first is not None:
        ban = consent.dismiss_banner(page, form["frame"].locator(f'[data-leadbot-idx="{first["idx"]}"]'), log, "pre-fill", "overlap")
        if ban["dismissed"] and not consent.first_field_visible(form):
            log.info("consent-banner: the dismissal closed the form; re-opening it once before filling")
            found = find_form(page, log)
            form = found["form"]
            ban["event"]["form_restored"] = "reopened-before-fill" if form else "FAILED"
            if not form:
                return result(False, "NO_FORM_FOUND", dealer_zip=dealer_zip, trigger_tries=found["tries"], note="form closed by consent-banner dismissal")
    mode = form_mode(form, page)
    captcha = sorted({k for fr in page.frames for k in ("recaptcha", "hcaptcha", "turnstile") if k in fr.url.lower()})
    res = fill_form(page, form, dealer_zip, log)
    form["filled"], form["dealer_zip"], form["consent_ticked"] = res["filled"], dealer_zip, res["consent_ticked"]  # lets the live path verify / redo the fill after a banner
    if keep is not None:  # the live path needs the live frame/group objects (not JSON-serialisable)
        keep["form"] = form
    detail = {**describe_form(form, vehicle), "mode": mode, "trigger": form["trigger"], "frame_url": form["frame"].url[:120], "form_id": form["group"]["id"],
              "buttons": form["group"]["buttons"], "form_origin": form["origin"],
              "preexisting_popup_forms": found["preexisting_popup_forms"], "dealer_zip": dealer_zip, "zip_source": zip_src,
              "captcha_widgets": captcha, "trigger_tries": found["tries"], **res}
    steps = multi_step_button(form["group"]["buttons"])
    if steps:  # not clicked in dry run: advancing could transmit a partial lead (see advance_if_safe)
        detail["multi_step"] = {"next_button": steps, "explored": False}
    if res["required_skipped"]:
        return result(False, "UNFILLED_REQUIRED", **detail)
    if not all(x["ok"] for x in res["filled"]):
        return result(False, "FILL_VERIFY_FAILED", **detail)
    return result(True, "OK", **detail)
