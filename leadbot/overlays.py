"""Generic overlay handling, run before each interaction. No site-specific rules.

Order: Escape -> close/dismiss controls inside visible dialogs -> verify target isn't covered
(and if it is, try the close control of whatever is covering it).

Protection of the target's own container: if the target sits inside a dialog/modal, or has a
position:fixed/sticky ancestor or a high-z-index positioned ancestor (a plain-div modal with no
dialog attributes), Escape is NOT pressed, and no container of the target is ever closed.
"""
from __future__ import annotations

from typing import Any

from playwright.sync_api import ElementHandle, Locator, Page
from .timing import timed, timed_fn  # noqa: F401

# In-page: clicks one close-like control inside each visible root that does not contain `keep`.
_CLOSE_FN = """({roots, keep}) => {
  const NAME = /^(close|dismiss|no,? thanks?|not now|maybe later|cancel|[x\\u00d7\\u2715\\u2716]|close (dialog|modal|popup|window))$/i;
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  let clicked = [];
  for (const root of roots) {
    if (!vis(root) || (keep && root.contains(keep))) continue;  // never touch the target's own container
    const ctl = [...root.querySelectorAll('button, [role=button], a, [aria-label], [title], .close, [class*=close]')]
      .filter(vis).find(e => {
        const name = (e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || e.textContent || '').trim();
        return NAME.test(name) || /\\bclose\\b/i.test(name) && name.length < 20;
      });
    if (ctl) { ctl.click(); clicked.push((ctl.getAttribute('aria-label') || ctl.innerText || 'close').trim().slice(0, 30)); }
  }
  return clicked;
}"""

_DIALOG_SEL = "dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true], .modal.show, .modal.in, .modal.open"

# In-page: is `el` inside a dialog, or under a fixed/sticky or high-z-index positioned ancestor?
HIGH_Z = 10
_PROTECTED_JS = """(el, [sel, highZ]) => {
  if (el.closest(sel)) return true;
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
    const s = getComputedStyle(n);
    if (s.position === 'fixed' || s.position === 'sticky') return true;
    const z = parseInt(s.zIndex, 10);
    if (!isNaN(z) && z >= highZ && s.position !== 'static') return true;
  }
  return false;
}"""

# One in-page step. Scrolls `el` to the viewport centre, then samples 5 points across it (centre + 4
# inset points). Any sample covered by a *floating widget* (small position:fixed/sticky element near a
# viewport corner that does not contain `el`, e.g. a chat teaser) gets that widget dismissed: its own
# close control first, and if it is still there on a later attempt it is hidden. Then the centre point
# (where a click lands) must be uncovered; if something else covers it, the close control of the first
# container (walking up from the covering element) is clicked. Returns {covered, by, closed, widgets}.
_UNCOVER_JS = "(el) => { const CLOSE = " + _CLOSE_FN + """;
  const NAME = /^(close|dismiss|no,? thanks?|not now|maybe later|minimi[sz]e|[x\\u00d7\\u2715\\u2716]|close (dialog|modal|popup|window|chat))$/i;
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect(), vw = innerWidth, vh = innerHeight;
  const centre = [r.left + r.width / 2, r.top + r.height / 2];  // always sampled, even if the page cannot scroll it into view
  const pts = [centre, ...[[.15, .2], [.85, .2], [.15, .8], [.85, .8]]
    .map(([fx, fy]) => [r.left + r.width * fx, r.top + r.height * fy])
    .filter(([x, y]) => x >= 0 && y >= 0 && x < vw && y < vh)];
  const foreign = t => t && el !== t && !el.contains(t) && !t.contains(el);
  const widgetOf = t => {
    let found = null;
    for (let n = t; n && n !== document.body && n !== document.documentElement; n = n.parentElement) {
      if (n.contains(el)) break;
      const s = getComputedStyle(n);
      if (s.position !== 'fixed' && s.position !== 'sticky') continue;
      // never a "widget": a lead modal (has form controls), a consent banner, or a dialog
      if (n.querySelector('input, select, textarea, form') || /cookie|consent|gdpr|onetrust|privacy|cmp|trustarc/i.test((n.id || '') + ' ' + (n.className || '') + ' ' + (n.getAttribute('aria-label') || ''))
          || n.matches('dialog, [role=dialog], [role=alertdialog], [aria-modal=true]')) continue;
      const b = n.getBoundingClientRect();
      if (b.width < 0.5 * vw && b.height < 0.5 * vh && b.width * b.height < 0.15 * vw * vh && (b.top < 140 || b.bottom > vh - 140) && (b.left < 140 || b.right > vw - 140)) found = n;
    }
    return found;
  };
  const widgets = new Set();
  for (const [x, y] of pts) { const t = document.elementFromPoint(x, y); if (foreign(t)) { const w = widgetOf(t); if (w) widgets.add(w); } }
  const dismissed = [];
  for (const w of widgets) {
    const ctl = [...w.querySelectorAll('button, [role=button], a, [aria-label], [title], .close, [class*=close]')].find(e =>
      NAME.test((e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || '').trim()));
    const tag = (w.tagName + '.' + (w.className || '')).toString().slice(0, 40);
    if (ctl && !w.hasAttribute('data-leadbot-tried')) { w.setAttribute('data-leadbot-tried', '1'); ctl.click(); dismissed.push('closed:' + tag); }
    else { w.style.setProperty('display', 'none', 'important'); dismissed.push('hidden:' + tag); }
  }
  const top = document.elementFromPoint(centre[0], centre[1]);  // null when off-screen: not covered
  if (!foreign(top)) return {covered: false, widgets: dismissed};
  const by = (top.tagName + (top.id ? '#' + top.id : '') + '.' + (top.className || '')).toString().slice(0, 60);
  const roots = []; for (let n = top; n && n !== document.body; n = n.parentElement) roots.push(n);
  const closed = CLOSE({roots, keep: el});
  let txt = ''; for (let n = top; n && n !== document.body && !txt; n = n.parentElement) txt = (n.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 100);
  return {covered: true, by, text: txt, closed: closed.length ? closed : dismissed, widgets: dismissed};
}"""


# What last covered a target that ensure_clickable gave up on: {"by": selector hint, "text": covering text}.
LAST_COVER: dict = {}

# Every floating widget closed or hidden during a run (pipeline copies this into result.json).
WIDGET_ACTIONS: list[dict] = []


def _anchor(page: Page, h: ElementHandle) -> ElementHandle:
    """The element in the MAIN document that holds `h` (the top-level <iframe> if h is in a frame)."""
    f = h.owner_frame()
    while f is not None and f.parent_frame is not None:
        h = f.frame_element()
        f = f.parent_frame
    return h


@timed_fn("overlays.clear")
def clear_overlays(page: Page, log: Any, keep: ElementHandle | None = None) -> list[str]:
    """Escape, then close controls inside visible dialogs. Returns what was clicked.

    `keep` is a main-document element we are about to use (see _anchor). Its protected status
    (inside a dialog / fixed / high-z ancestor) disables Escape; its containers are never closed.
    """
    clicked: list[str] = []
    try:
        protected = bool(keep and keep.evaluate(_PROTECTED_JS, [_DIALOG_SEL, HIGH_Z]))
        if not protected:
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
        roots = page.query_selector_all(_DIALOG_SEL)
        if roots:
            clicked = page.evaluate(_CLOSE_FN, {"roots": roots, "keep": keep})
            if clicked:
                page.wait_for_timeout(300)
                log.info("overlay: closed dialog control(s) %s", clicked)
    except Exception as e:  # never let overlay cleanup kill a run
        log.info("overlay: cleanup error %s: %s", type(e).__name__, str(e)[:200])
    return clicked


@timed_fn("overlays.ensure_clickable")
def ensure_clickable(page: Page, target: Locator, log: Any) -> bool:
    """Call before clicking/typing. True if the target is visible and not covered."""
    try:
        h = target.element_handle(timeout=3000)
    except Exception:
        return False
    if h is None:
        return False
    LAST_COVER.clear()
    anchor = _anchor(page, h)
    clear_overlays(page, log, keep=anchor)
    # Check the target in its own document, and (for iframes) the iframe element in the main one.
    checks = [h] if anchor is h else [h, anchor]
    for el in checks:
        for attempt in range(3):
            try:
                res = (el.owner_frame() or page.main_frame).evaluate(_UNCOVER_JS, el)
            except Exception as e:
                log.info("overlay: uncover check failed (%s): %s", type(e).__name__, str(e)[:160])
                return False
            if res.get("widgets"):
                log.info("overlay: floating widget(s) dismissed: %s", res["widgets"])
                for w in res["widgets"]:
                    action, _, tag = w.partition(":")
                    WIDGET_ACTIONS.append({"action": action, "element": tag, "page": page.url.split("?")[0]})
            if not res["covered"]:
                break
            log.info("overlay: target covered by %s (attempt %d) closed=%s", res["by"], attempt + 1, res["closed"])
            LAST_COVER.clear(); LAST_COVER.update(by=res["by"], text=res.get("text", ""))
            if not res["closed"]:
                return False
            page.wait_for_timeout(300)
        else:
            return False
    return True
