"""VDP stage: pick one vehicle from the inventory page and open its details page."""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Page

from . import budget
from .browser import detect_block, navigate_ex, settle
from .inventory import same_site
from .models import StageResult
from .overlays import ensure_clickable
from .timing import timed, timed_fn  # noqa: F401

VIN_RX = re.compile(r"(?<![A-Za-z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])", re.I)
VIN_STRICT = re.compile(r"(?<![A-Za-z0-9])(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])")

# (regex over path, weight, label)
PATH_RULES: list[tuple[re.Pattern[str], float, str]] = [
    (re.compile(r"/(vehicle-?details?|viewdetails|vdp|vehicledetails)\b", re.I), 6, "path:vehicle-details"),
    (re.compile(r"/(new|inventory|vehicle|vehicles)/.*\b(19|20)\d\d\b", re.I), 4, "path:year-under-inventory"),
    (re.compile(r"(^|/)(new|used)-(19|20)\d\d-", re.I), 4, "path:new-YEAR-slug"),
    (re.compile(r"/(new|vehicle|vehicles|inventory)/", re.I), 2, "path:/new|vehicle|inventory/"),
]
EXCLUDE = re.compile(
    r"compare|financ|payment|calculator|trade|lease-|specials?|service|parts|contact|about|hours|directions|"
    r"research|build-and-price|brochure|/used|pre-?owned|certified|saved|favorites?|"
    r"/new-inventory/?(index\.\w+)?$|/new-vehicles/?$|/inventory/new/?$|/searchnew",
    re.I)
FILTER_KEYS = {"make", "model", "year", "years", "trim", "modelandtrim", "body", "bodystyle", "price", "fuel",
               "drive", "color", "transmission", "page", "sort", "paymenttype", "condition", "type"}
MIN_SCORE = 5.0


def score_vehicle_link(href: str, text: str, region: str = "body", inventory_url: str = "") -> tuple[float, list[str]]:
    p = urlparse(href)
    if p.scheme not in ("http", "https") or region in ("nav", "header", "footer"):
        return 0.0, []
    if inventory_url and p.path.rstrip("/") == urlparse(inventory_url).path.rstrip("/"):
        return 0.0, ["same-as-inventory"]
    if EXCLUDE.search(p.path) or re.search(r"compare|finance|financing", text or "", re.I):
        return 0.0, ["excluded"]
    score, why = 0.0, []
    if VIN_STRICT.search(p.path.upper()) or VIN_STRICT.search(p.query.upper()):
        score += 8
        why.append("vin-in-href")
    hits = [(w, lab) for rx, w, lab in PATH_RULES if rx.search(p.path)]
    if hits:
        w, lab = max(hits)
        score += w
        why.append(lab)
    if score == 0:
        return 0.0, []
    # filter/search-result links (many facet params, no VIN) are not single vehicles
    keys = {k.lower() for k in parse_qs(p.query)}
    if len(keys & FILTER_KEYS) >= 1 and "vin-in-href" not in why:
        return 0.0, ["filter-link"]
    segs = [s for s in p.path.split("/") if s]
    if re.search(r"(19|20)\d\d", p.path) and any(len(s) > 25 for s in segs):
        score += 2
        why.append("long-year-slug")
    if re.match(r"\s*(new\s+)?(19|20)\d\d\s+[A-Za-z]", text or ""):
        score += 2
        why.append("text:year+make")
    if re.search(r"view details|details|get .*price", text or "", re.I):
        score += 1
        why.append("text:details")
    return round(score, 2), why


_LINKS_JS = """() => [...document.querySelectorAll('a[href]')].map(a => {
  const region = a.closest('nav') ? 'nav' : a.closest('header') ? 'header' : a.closest('footer') ? 'footer' : 'body';
  const card = a.closest('[class*=card], [class*=vehicle], [class*=item], article, li');
  const img = a.querySelector('img');
  const t = (a.innerText || a.getAttribute('aria-label') || a.title || (img && img.alt) || '').trim();
  const r = a.getBoundingClientRect();
  return {href: a.href, text: t.slice(0, 120), region, cardText: card ? card.innerText.trim().slice(0, 120) : '', shown: r.width > 0 && r.height > 0};
})"""

# VOCABULARY (not structural): class-name fragments that dealer platforms commonly use for a vehicle card. Used only
# by the last-resort 'click the first card' fallback; the primary path scores links by URL/text. Extend, don't special-case.
CARD_SELECTORS = '[data-vin], [class*="vehicle-card"], [class*="inventory-item"], [class*="vehicle-item"], [class*="srp-list-item"], [class*="result-item"]'


SCROLL_QUIET_MS = 300   # after a scroll step: link count unchanged this long = lazy cards have loaded
SCROLL_STEP_MAX_MS = 900


def _links_quiet(page: Page, quiet_ms: int = SCROLL_QUIET_MS, max_ms: int = SCROLL_STEP_MAX_MS) -> None:
    """Condition wait in place of a fixed sleep: return once the number of links stops changing for quiet_ms
    (lazy-loaded vehicle cards add links), at most max_ms."""
    t0 = time.time()
    last, since = None, t0
    while True:
        try:
            n = page.evaluate("() => document.querySelectorAll('a[href]').length")
        except Exception:
            n = None
        now = time.time()
        if n != last:
            last, since = n, now
        elif (now - since) * 1000 >= quiet_ms:
            return
        if (now - t0) * 1000 >= max_ms:
            return
        page.wait_for_timeout(100)


@timed_fn("vdp.scroll")
def _scroll(page: Page) -> None:
    for _ in range(3):
        page.mouse.wheel(0, 900)
        _links_quiet(page)
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(150)


@timed_fn("vdp.check")
def _looks_like_vdp(page: Page, inv_url: str) -> str | None:
    """Return rejection reason or None."""
    if page.url.split("#")[0].rstrip("/") == inv_url.split("#")[0].rstrip("/"):
        return "same-url"
    try:
        body = page.inner_text("body", timeout=5000)
        title = page.title()
    except Exception:
        return "unreadable"
    if re.search(r"not found|404", title, re.I):
        return "title-404"
    has_year = re.search(r"\b(19|20)\d\d\b", body)
    if VIN_STRICT.search(body.upper()) or (has_year and "$" in body):
        return None
    return "no-vin-or-price"


@timed_fn("vdp.info")
def vehicle_info(page: Page, source: str, heuristics: list[str]) -> dict:
    try:
        h1 = page.locator("h1").first.inner_text(timeout=2000).strip()[:120]
    except Exception:
        h1 = page.title()[:120]
    try:
        m = VIN_STRICT.search(page.inner_text("body", timeout=3000).upper())
    except Exception:
        m = None
    return {"url": page.url, "title": h1, "vin": m.group(0) if m else None, "source": source, "heuristics": heuristics}


SUB_LISTING_TRIES = 2
_COUNT_RX = re.compile(r"^\s*(\d{1,4})\s+(?:new\s+)?(?:19|20)\d\d\b", re.I)   # a model-group tile: "72  2027 Honda CR-V"


def rank_vehicle_links(items: list[dict], list_url: str) -> list[dict]:
    """Vehicle-link candidates among the links of a results page (`items` from _LINKS_JS), best first."""
    cands: dict[str, dict] = {}
    for it in items:
        href = it["href"].split("#")[0]
        if not it["shown"] or not same_site(href, list_url):
            continue
        score, why = score_vehicle_link(href, it["text"] or it["cardText"], it["region"], list_url)
        if score >= MIN_SCORE and (href not in cands or cands[href]["score"] < score):
            cands[href] = {"url": href, "score": score, "heuristics": why, "text": (it["text"] or it["cardText"])[:80]}
    return sorted(cands.values(), key=lambda c: -c["score"])  # stable: page order breaks ties


def sub_listings(items: list[dict], inv_url: str) -> list[dict]:
    """When the inventory page lists GROUPS (model tiles: "72 2027 Honda CR-V") rather than vehicles, its body links go to
    narrower listings of the same inventory: a deeper path under the inventory path (/inventory/new/honda/cr-v) or the same
    path with filter parameters (?model=CR-V). Those are rejected as vehicle links (filter links), so the page has zero
    vehicle candidates. Returns them, tiles that show a vehicle count first (largest first), then page order."""
    inv = urlparse(inv_url)
    base = inv.path.rstrip("/")
    out: dict[str, dict] = {}
    for i, it in enumerate(items):
        href = it["href"].split("#")[0]
        if not it["shown"] or it["region"] != "body" or not same_site(href, inv_url):
            continue
        p = urlparse(href)
        path = p.path.rstrip("/")
        deeper = bool(base) and path.startswith(base + "/")
        filtered = path == base and bool({k.lower() for k in parse_qs(p.query)} & FILTER_KEYS)
        if not (deeper or filtered) or EXCLUDE.search(path[len(base):] if deeper else "") or VIN_STRICT.search(href.upper()):
            continue
        text = it["text"] or it["cardText"]
        m = _COUNT_RX.match(text or "")
        count = int(m.group(1)) if m else 0
        has_year = bool(re.search(r"\b(19|20)\d\d\b", f"{text} {p.path} {p.query}"))
        if not (count or has_year):
            continue
        if href not in out:
            out[href] = {"url": href, "text": (text or "")[:80], "vehicle_count": count, "order": i}
    return sorted(out.values(), key=lambda c: (-(c["vehicle_count"] > 0), -c["vehicle_count"], c["order"]))


def find_vehicle(page: Page, inv_url: str, ev) -> StageResult:
    t0 = time.time()
    log = ev.log
    attempts: list[dict] = []
    blocked_kinds: list[str] = []

    def result(ok: bool, reason: str, blocked: str | None = None, **detail) -> StageResult:
        detail["attempts"] = attempts
        return StageResult("VDP", ok, reason, detail, blocked, round(time.time() - t0, 2), ev.screenshot(page, "vdp"))

    _scroll(page)
    items = page.evaluate(_LINKS_JS)
    ranked = rank_vehicle_links(items, inv_url)
    log.info("vdp: %d candidates; top=%s", len(ranked), [(c["url"], c["score"]) for c in ranked[:3]])
    list_url = inv_url  # the results page the vehicle links come from (a sub-listing after the descent below)
    if not ranked:  # a page of model groups, not vehicles: open one group's listing (one level, at most 2 tries)
        subs = sub_listings(items, inv_url)
        log.info("vdp: no vehicle links; %d sub-listing link(s) %s", len(subs), [(x["url"], x["vehicle_count"]) for x in subs[:3]])
        for i, sl in enumerate(subs[:SUB_LISTING_TRIES]):
            budget.check("vdp")
            if i:
                navigate_ex(page, inv_url, log)  # back to the group page so the next tile can be clicked
            try:
                navigate_ex(page, sl["url"], log, via_click=True)
            except Exception as e:
                attempts.append({"url": sl["url"], "source": "sub-listing", "rejected": f"nav-error:{type(e).__name__}"})
                continue
            _scroll(page)
            sub_ranked = rank_vehicle_links(page.evaluate(_LINKS_JS), page.url)
            attempts.append({"url": sl["url"], "source": "sub-listing", "text": sl["text"], "vehicle_count": sl["vehicle_count"],
                             "landed": page.url, "vehicle_links": len(sub_ranked), "rejected": None if sub_ranked else "no-vehicle-links"})
            log.info("vdp: sub-listing %s -> %d candidates", page.url, len(sub_ranked))
            if sub_ranked:
                ranked, list_url = [{**c, "heuristics": c["heuristics"] + ["via-sub-listing"]} for c in sub_ranked], page.url
                break

    for c in ranked[:3]:
        budget.check("vdp")
        try:
            resp, how = navigate_ex(page, c["url"], log, via_click=True)  # CLICK the card link
        except Exception as e:
            attempts.append({**c, "rejected": f"nav-error:{type(e).__name__}"})
            continue
        block = detect_block(page, resp.status if resp else None)
        bad = f"blocked:{block}" if block else (f"http-{resp.status}" if resp and resp.status >= 400 else _looks_like_vdp(page, list_url))
        attempts.append({**c, "nav": how, "rejected": bad})
        if bad is None:
            return result(True, "OK_LINK", vehicle=vehicle_info(page, "link", c["heuristics"]))
        if block:
            blocked_kinds.append(block)
        with timed("vdp.back"):
            page.goto(list_url, wait_until="domcontentloaded")  # back to the results page for the next try

    # Fallback: click the first vehicle card.
    try:
        page.goto(list_url, wait_until="domcontentloaded")
        settle(page, max_s=2.5)  # condition wait (was a fixed 1.5 s)
        card = page.locator(CARD_SELECTORS).first
        if card.count():
            target = card.locator("a[href]").first if card.locator("a[href]").count() else card
            if ensure_clickable(page, target, log):
                before = page.url
                target.click(timeout=4000)
                try:  # condition wait (was a fixed 2.5 s): the URL changes, then the page settles
                    page.wait_for_url(lambda u: u != before, timeout=4000, wait_until="domcontentloaded")
                except Exception:
                    pass
                settle(page, max_s=2.5)
                bad = _looks_like_vdp(page, list_url)
                attempts.append({"url": page.url, "source": "card-click", "rejected": bad})
                if bad is None:
                    return result(True, "OK_CARD_CLICK", vehicle=vehicle_info(page, "card-click", ["first-card-click"]))
    except Exception as e:
        attempts.append({"source": "card-click", "rejected": f"error:{type(e).__name__}"})
    if blocked_kinds:
        return result(False, "BLOCKED", max(set(blocked_kinds), key=blocked_kinds.count))
    return result(False, "NO_VEHICLE_FOUND")
