"""Browser launch, consent-banner dismissal, and bot-challenge detection."""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Iterator

from playwright.sync_api import Page, sync_playwright

from . import budget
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
        ctx.set_default_timeout(15000)
        page = ctx.new_page()
        try:
            yield page
        finally:
            ctx.close()
            browser.close()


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

_NAV_AWAY_JS = """(el) => { const a = el.closest('a[href]'); if (!a) return false;
  const h = a.getAttribute('href') || ''; if (h === '' || h.startsWith('#') || h.startsWith('javascript')) return false;
  return new URL(a.href, location.href).href.split('#')[0] !== location.href.split('#')[0]; }"""


def dismiss_consent(page: Page, log: Any) -> str | None:
    """Click the most privacy-preserving consent control found. Returns its label.

    Only controls that stay on the same URL are clicked (links to other pages are skipped), and if a
    click still changed the URL we go back.
    """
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


def _click_nav(page: Page, loc: Any, timeout: int):
    """One click expected to navigate. Returns the Response (reloading for a status after a same-document
    navigation), or raises on timeout (= the click did not navigate)."""
    with page.expect_navigation(wait_until="domcontentloaded", timeout=min(timeout, 6000)) as nav:
        loc.click(timeout=4000)
    resp = nav.value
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


def navigate_ex(page: Page, url: str, log: Any, timeout: int = 30000, via_click: bool = False, pick_child: Any = None):
    """goto/click + short settle + consent dismissal. Returns (response, method): 'click', 'click-menu'
    (opened a collapsed menu first), 'click-menu-child' (the link was a menu toggle; clicked a revealed
    child), or 'goto' (typed navigation, Referer preserved)."""
    budget.check("navigate")
    method = "goto"
    resp: Any = False
    if via_click:
        got = _click_to(page, url, log, timeout, pick_child)
        if got is not False:
            resp, method = got
    if resp is False:
        ref = page.url if page.url.startswith("http") else None
        resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout, referer=ref)
    try:
        page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:
        pass
    dismiss_consent(page, log)
    clear_overlays(page, log)
    return resp, method


def navigate(page: Page, url: str, log: Any, timeout: int = 30000, via_click: bool = False):
    """Use for EVERY navigation. See navigate_ex."""
    return navigate_ex(page, url, log, timeout, via_click)[0]
