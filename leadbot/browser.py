"""Browser launch, consent-banner dismissal, and bot-challenge detection."""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from typing import Any, Iterator

from playwright.sync_api import Page, sync_playwright

from . import budget, timing
from .timing import timed, timed_fn
from .overlays import clear_overlays

# (kind, regex over page title + html). Detection only; we never try to solve these.
BLOCK_SIGNATURES: list[tuple[str, re.Pattern[str]]] = [
    ("CLOUDFLARE", re.compile(r"just a moment\.\.\.|cf-chl|challenges\.cloudflare\.com|cf-turnstile|attention required! \| cloudflare|"
                              r"sorry, you have been blocked|performing security verification|cloudflare ray id", re.I)),
    ("PERIMETERX", re.compile(r"px-captcha|perimeterx|press & hold", re.I)),
    ("DATADOME", re.compile(r"captcha-delivery\.com|datadome", re.I)),
    ("AKAMAI", re.compile(r"<title>\s*access denied\s*</title>|reference #\d+\.[0-9a-f]+\.\d+|errors\.edgesuite\.net", re.I)),
    ("INCAPSULA", re.compile(r"incapsula incident|_incapsula_resource", re.I)),
    ("RECAPTCHA", re.compile(r"g-recaptcha|google\.com/recaptcha/api2/anchor", re.I)),
    ("HCAPTCHA", re.compile(r"h-captcha|hcaptcha\.com/captcha", re.I)),
    ("GENERIC_CHALLENGE", re.compile(r"verify you are (a )?human|are you a robot|unusual traffic", re.I)),
]
# Kinds that only count as a block if the page is *mostly* a challenge (a reCAPTCHA widget
# on a contact form is not a blocked homepage).
EMBEDDED_WIDGET_KINDS = {"RECAPTCHA", "HCAPTCHA"}


def normal_user_agent(browser_version: str) -> str:
    """UA a regular desktop Chrome sends. Headless Chromium's default UA contains 'HeadlessChrome',
    which Cloudflare-fronted sites reject (see BLOCKERS.md). Version comes from the launched browser."""
    return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{browser_version} Safari/537.36")


ACTION_TIMEOUT_MS = 5000       # default for any action without an explicit timeout (was 15 s)
NAVIGATION_TIMEOUT_MS = 15000  # default for goto/go_back/reload without an explicit timeout (unchanged)

# Default browser preference: installed Chrome, then installed Edge, then Playwright's bundled
# Chromium (None). Results depend on the browser: see BLOCKERS.md (Akamai) and README.
DEFAULT_CHANNELS: list[str | None] = ["chrome", "msedge", None]


def channel_order(requested: str | None) -> list[str | None]:
    """Channels to try, in order. No request = the default preference list. An explicit request is
    honoured exactly (no silent fallback); 'chromium' means the bundled build."""
    if requested is None:
        return list(DEFAULT_CHANNELS)
    if requested.lower() in ("chromium", "bundled"):
        return [None]
    return [requested]


@contextmanager
def open_page(headed: bool, channel: str | None, info: dict | None = None) -> Iterator[Page]:
    """Launch a browser and yield a page. `info` (if given) is filled with what was actually used."""
    with sync_playwright() as pw:
        browser, used, failed = None, None, []
        t_launch = time.perf_counter()
        for ch in channel_order(channel):
            kwargs: dict[str, Any] = {"headless": not headed}
            if ch:
                kwargs["channel"] = ch
            try:
                browser, used = pw.chromium.launch(**kwargs), ch
                break
            except Exception as e:
                failed.append({"channel": ch or "chromium", "error": str(e).splitlines()[0][:120]})
        if browser is None:
            raise RuntimeError(f"no usable browser: {failed}")
        ua = normal_user_agent(browser.version)
        if info is not None:
            info.update(requested=channel or "default", used=used or "chromium (bundled)", version=browser.version,
                        headless=not headed, user_agent=ua, unavailable=failed)
        ctx = browser.new_context(viewport={"width": 1366, "height": 850}, locale="en-US", user_agent=ua)
        ctx.set_default_timeout(ACTION_TIMEOUT_MS)                 # clicks/reads that normally take < 3 s never wait 15-30 s
        ctx.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)  # page loads keep their own, longer limit
        page = ctx.new_page()
        timing.add("browser.launch", time.perf_counter() - t_launch)
        try:
            yield page
        finally:
            ctx.close()
            browser.close()


@timed_fn("detect_block")
def detect_block(page: Page, status: int | None) -> str | None:
    """Return a block kind (e.g. 'CLOUDFLARE', 'HTTP_403') or None."""
    try:
        html = page.content()
        title = page.title()
    except Exception:
        return None
    blob = f"<title>{title}</title>" + html[:200_000]
    text_len = len(re.sub(r"<[^>]+>", " ", html))
    for kind, rx in BLOCK_SIGNATURES:
        if rx.search(blob):
            if kind in EMBEDDED_WIDGET_KINDS and text_len > 3000:
                continue
            return kind
    if status in (401, 403, 429):
        return f"HTTP_{status}"
    return None


# Privacy-preserving first; we never click "accept". No "do not sell/share" patterns: those are
# usually links to a privacy page, not a banner control.
_CONSENT_PRIORITY = [
    r"^(reject|decline|deny|refuse|disagree)( all| targeting| non-?essential| optional| additional)?( cookies)?$",
    r"(reject|decline|deny) (all|non-?essential|optional|targeting)",
    r"(only|just) (necessary|essential|required)",
    r"(necessary|essential|required) (cookies )?only",
    r"^(no,? thanks?|no thank you|i do not accept)$",
    r"^(close|dismiss|not now|maybe later)$",
]

_CONSENT_PRECHECK_JS = """(pats) => { const rxs = pats.map(p => new RegExp(p, 'i'));
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const names = e => { const out = [e.getAttribute('aria-label'), e.innerText, e.textContent, e.value, e.title];
    for (const id of (e.getAttribute('aria-labelledby') || '').split(/\\s+/)) { const l = id && document.getElementById(id); if (l) out.push(l.textContent); }
    for (const i of e.querySelectorAll('img[alt]')) out.push(i.alt);
    return out.map(norm).filter(Boolean); };
  const SEL = 'button, a, [role=button], [role=link], input[type=button], input[type=submit]';
  const hit = e => { const r = e.getBoundingClientRect(); if (r.width < 1 || r.height < 1) return false;
    return names(e).some(n => n.length < 120 && rxs.some(rx => rx.test(n))); };
  const walk = root => { for (const e of root.querySelectorAll('*')) {   // open shadow roots too (get_by_role sees them)
      if (e.matches(SEL) && hit(e)) return true;
      if (e.shadowRoot && walk(e.shadowRoot)) return true; } return false; };
  return walk(document); }"""

_NAV_AWAY_JS = """(el) => { const a = el.closest('a[href]'); if (!a) return false;
  const h = a.getAttribute('href') || ''; if (h === '' || h.startsWith('#') || h.startsWith('javascript')) return false;
  return new URL(a.href, location.href).href.split('#')[0] !== location.href.split('#')[0]; }"""


@timed_fn("nav.consent_buttons")
def dismiss_consent(page: Page, log: Any) -> str | None:
    """Click the most privacy-preserving consent control found. Returns its label.

    Only controls that stay on the same URL are clicked (links to other pages are skipped), and if a
    click still changed the URL we go back.
    One JS pass first: when no visible button/link has a name matching any pattern, the 12 accessibility-role queries
    (up to ~2 s on heavy pages, on every navigation) are skipped. The pre-check is deliberately looser than the role
    query (several name sources), so it can only skip work, never a control the role query would have found.
    """
    try:
        if not page.evaluate(_CONSENT_PRECHECK_JS, _CONSENT_PRIORITY):
            return None
    except Exception:
        pass  # fall through to the full search
    for pat in _CONSENT_PRIORITY:
        rx = re.compile(pat, re.I)
        for role in ("button", "link"):
            try:
                loc = page.get_by_role(role, name=rx)  # type: ignore[arg-type]
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    if not el.is_visible() or el.evaluate(_NAV_AWAY_JS):
                        continue
                    before = page.url
                    label = (el.inner_text() or el.get_attribute("aria-label") or "").strip()[:60]
                    el.click(timeout=2000)
                    page.wait_for_timeout(400)
                    log.info("consent: clicked %r", label)
                    if page.url.split("#")[0] != before.split("#")[0]:
                        log.info("consent: click changed URL to %s; going back", page.url)
                        page.go_back(wait_until="domcontentloaded")
                    return label
            except Exception:
                continue
    return None


_FIND_LINK_JS = """(target) => {
  const norm = u => { try { const x = new URL(u, location.href); x.hash = ''; return x.href.replace(/\\/$/, ''); } catch (e) { return ''; } };
  const want = norm(target);
  document.querySelectorAll('[data-leadbot-nav]').forEach(e => e.removeAttribute('data-leadbot-nav'));
  for (const a of document.querySelectorAll('a[href]')) {
    if (norm(a.href) !== want) continue;
    const r = a.getBoundingClientRect(), s = getComputedStyle(a);
    if (r.width < 2 || r.height < 2 || s.visibility === 'hidden' || s.display === 'none') continue;
    a.removeAttribute('target'); a.setAttribute('data-leadbot-nav', '1'); return true;
  }
  return false;
}"""


# Collapsed menus. A link that exists but is not visible sits in a closed menu: find the visible
# toggle (a sibling of the submenu's ancestors) and tag it.
_FIND_TOGGLE_JS = """(target) => {
  const norm = u => { try { const x = new URL(u, location.href); x.hash = ''; return x.href.replace(/\\/$/, ''); } catch (e) { return ''; } };
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  document.querySelectorAll('[data-leadbot-toggle]').forEach(e => e.removeAttribute('data-leadbot-toggle'));
  const want = norm(target);
  const link = [...document.querySelectorAll('a[href]')].find(a => norm(a.href) === want && !vis(a));
  if (!link) return null;
  for (let n = link.parentElement, d = 0; n && n.parentElement && d < 6; n = n.parentElement, d++) {
    for (const t of n.parentElement.querySelectorAll(':scope > a, :scope > button, :scope > [aria-haspopup], :scope > [aria-expanded]')) {
      if (t === link || t.contains(link) || !vis(t)) continue;
      const h = t.tagName === 'A' ? (t.getAttribute('href') || '') : '';
      const navigates = t.tagName === 'A' && h !== '' && !h.startsWith('#') && !h.startsWith('javascript');
      t.setAttribute('data-leadbot-toggle', '1');
      return {navigates, text: (t.innerText || '').trim().slice(0, 40)};
    }
  }
  return null;
}"""
_VISIBLE_LINKS_JS = """() => [...document.querySelectorAll('a[href]')].filter(a => { const r = a.getBoundingClientRect(), s = getComputedStyle(a);
  return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; })
  .map(a => ({href: a.href.split('#')[0], text: (a.innerText || a.textContent || '').trim().slice(0, 80)}))"""
_TAG_HREF_JS = """(href) => { document.querySelectorAll('[data-leadbot-nav]').forEach(e => e.removeAttribute('data-leadbot-nav'));
  for (const a of document.querySelectorAll('a[href]')) { if (a.href.split('#')[0] !== href) continue;
    const r = a.getBoundingClientRect(), s = getComputedStyle(a);
    if (r.width < 2 || r.height < 2 || s.visibility === 'hidden' || s.display === 'none') continue;
    a.removeAttribute('target'); a.setAttribute('data-leadbot-nav', '1'); return true; } return false; }"""


def _reveal_link(page: Page, url: str, log: Any) -> bool:
    """`url` exists on the page but is hidden in a collapsed menu: hover its parent toggle, then click it. If the
    click navigated away (the toggle was a real link) go back. True once the link is visible."""
    info = page.evaluate(_FIND_TOGGLE_JS, url)
    if not info:
        return False
    toggle = page.locator("[data-leadbot-toggle]").first
    try:
        toggle.hover(timeout=2000)
        page.wait_for_timeout(350)
        if page.evaluate(_FIND_LINK_JS, url):
            log.info("navigate: opened menu %r by hover", info["text"])
            return True
        start = page.url
        toggle.click(timeout=2000)
        page.wait_for_timeout(500)
        if page.url != start:  # the toggle was a real link and left the page: undo, use another route
            log.info("navigate: menu toggle %r navigated to %s; going back", info["text"], page.url)
            page.go_back(wait_until="domcontentloaded")
            return False
        if page.evaluate(_FIND_LINK_JS, url):
            log.info("navigate: opened menu %r by click", info["text"])
            return True
    except Exception as e:
        log.info("navigate: could not open menu (%s)", type(e).__name__)
    return False


NAV_START_S = 2.5   # a click that has not started a navigation by then only toggled something (a menu)
NAV_COMMIT_MS = 12000  # a navigation that started must commit (response headers) within this


def _click_nav(page: Page, loc: Any, timeout: int):
    """One click expected to navigate. Returns the Response (reloading for a status after a same-document
    navigation), or raises (= the click did not navigate). Condition waits, no fixed 6 s window:
      * the click must START a navigation (a main-frame navigation request, or a same-document URL change) within
        NAV_START_S, else it only opened a menu and we say so at once;
      * a navigation that started gets the full timeout to commit and reach DOMContentLoaded (a slow page used to
        look like a failed click and was then loaded a second time with goto)."""
    started: list[Any] = []

    def on_request(req: Any) -> None:
        try:
            if req.is_navigation_request() and req.frame == page.main_frame:
                started.append(req)
        except Exception:
            pass

    start_url = page.url
    page.on("request", on_request)
    try:
        with page.expect_navigation(wait_until="commit", timeout=min(timeout, NAV_COMMIT_MS)) as nav:
            loc.click(timeout=4000)
            t_end = time.time() + NAV_START_S
            while not started and page.url == start_url and time.time() < t_end:
                page.wait_for_timeout(100)
            if not started and page.url == start_url:
                raise TimeoutError(f"click started no navigation within {NAV_START_S:.1f}s")
    finally:
        page.remove_listener("request", on_request)
    resp = nav.value
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout)
    except Exception:
        pass  # committed but slow: carry on with what is there (the settle and the page checks follow)
    if resp is None:  # same-document (SPA) navigation: no Response object, so reload for a status
        resp = page.goto(page.url, wait_until="domcontentloaded", timeout=timeout, referer=page.url)
    return resp


def _click_to(page: Page, url: str, log: Any, timeout: int, pick_child: Any = None):
    """Navigate by clicking a link to `url` on the current page (a normal user navigation: Referer, history
    and Sec-Fetch headers as a click produces them).

    * link hidden in a collapsed menu -> open the menu (hover, then click if the toggle does not navigate);
    * the click only toggled a menu (no navigation) and `pick_child(text, href) -> score` is given ->
      click the best newly revealed link.
    Returns (Response, 'click' | 'click-menu' | 'click-menu-child') or False."""
    from .overlays import ensure_clickable

    method = "click"
    try:
        if not page.evaluate(_FIND_LINK_JS, url):
            if not _reveal_link(page, url, log) or not page.evaluate(_FIND_LINK_JS, url):
                return False
            method = "click-menu"
        loc = page.locator("[data-leadbot-nav]")
        if not ensure_clickable(page, loc, log):
            return False
        before = {x["href"] for x in page.evaluate(_VISIBLE_LINKS_JS)}
        start = page.url
        try:
            return _click_nav(page, loc, timeout), method
        except Exception:
            if not pick_child or page.url != start:
                raise
        # The click toggled a menu instead of navigating: look at what became visible.
        fresh = [x for x in page.evaluate(_VISIBLE_LINKS_JS) if x["href"] not in before and x["href"] != url]
        scored = sorted(((pick_child(x["text"], x["href"]), x) for x in fresh), key=lambda t: -t[0])
        if not scored or scored[0][0] <= 0:
            log.info("navigate: click did not navigate and revealed no usable link")
            return False
        best = scored[0][1]
        log.info("navigate: menu opened; clicking revealed link %r -> %s", best["text"], best["href"])
        if not page.evaluate(_TAG_HREF_JS, best["href"]) or not ensure_clickable(page, page.locator("[data-leadbot-nav]"), log):
            return False
        return _click_nav(page, page.locator("[data-leadbot-nav]"), timeout), "click-menu-child"
    except Exception as e:
        log.info("navigate: click to %s failed (%s); falling back to goto", url, type(e).__name__)
        return False


SETTLE_MAX_S = 4.0     # never longer than the old wait (networkidle capped at 4 s; dealer sites never go network-idle)
SETTLE_QUIET_S = 0.6   # after the load event: links/buttons/inputs unchanged this long = rendered
SETTLE_QUIET_EARLY_S = 2.5  # before the load event (third-party tags delay it 5 s+): unchanged this long also counts.
# Measured on dealer pages: links/buttons/inputs keep arriving 2-4 s after DOMContentLoaded (lead-form triggers are often
# JS-rendered), so a short quiet window would cut that content off; iframes and body children change constantly
# (tracking tags) and are deliberately NOT part of the signature.
SETTLE_POLL_MS = 200
_DOM_SIG_JS = """() => [document.readyState, document.querySelectorAll('a[href]').length,
  document.querySelectorAll('button,[role=button],input[type=submit],input[type=button]').length,
  document.querySelectorAll('input,select,textarea').length].join(':')"""


def settle(page: Page, max_s: float = SETTLE_MAX_S) -> str:
    """Condition wait after a navigation, in place of a fixed sleep: return once the page's interactive elements (links,
    buttons, inputs, iframes) stop changing (SETTLE_QUIET_S after the load event, SETTLE_QUIET_EARLY_S before it), or at
    max_s. Returns how it ended: 'quiet', 'quiet-early' or 'max'."""
    t0 = time.time()
    last, since = None, t0
    while True:
        try:
            sig = page.evaluate(_DOM_SIG_JS)
        except Exception:  # mid-navigation: keep waiting
            sig = None
        now = time.time()
        if sig is None or sig != last:
            last, since = sig, now
        elif now - since >= (SETTLE_QUIET_S if sig.startswith("complete") else SETTLE_QUIET_EARLY_S):
            return "quiet" if sig.startswith("complete") else "quiet-early"
        if now - t0 >= max_s:
            return "max"
        page.wait_for_timeout(SETTLE_POLL_MS)


def navigate_ex(page: Page, url: str, log: Any, timeout: int = 30000, via_click: bool = False, pick_child: Any = None):
    """goto/click + short settle + consent dismissal. Returns (response, method): 'click', 'click-menu'
    (opened a collapsed menu first), 'click-menu-child' (the link was a menu toggle; clicked a revealed
    child), or 'goto' (typed navigation, Referer preserved)."""
    budget.check("navigate")
    method = "goto"
    resp: Any = False
    if via_click:
        with timed("nav.click"):
            got = _click_to(page, url, log, timeout, pick_child)
        if got is not False:
            resp, method = got
    if resp is False:
        ref = page.url if page.url.startswith("http") else None
        with timed("nav.goto"):
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout, referer=ref)
    with timed("nav.settle"):
        timing.add("nav.settle_ended." + settle(page), 0.0)  # counts how settles end: quiet / quiet-early / max
    dismiss_consent(page, log)
    with timed("nav.overlays"):
        clear_overlays(page, log)
    return resp, method


def navigate(page: Page, url: str, log: Any, timeout: int = 30000, via_click: bool = False):
    """Use for EVERY navigation. See navigate_ex."""
    return navigate_ex(page, url, log, timeout, via_click)[0]
