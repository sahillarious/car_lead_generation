"""VDP stage: pick one vehicle from the inventory page and open its details page."""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Page

from . import budget
from .browser import detect_block, navigate_ex
from .inventory import same_site
from .models import StageResult
from .overlays import ensure_clickable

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


def _scroll(page: Page) -> None:
    for _ in range(3):
        page.mouse.wheel(0, 900)
        page.wait_for_timeout(500)
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(300)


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
    cands: dict[str, dict] = {}
    for it in items:
        href = it["href"].split("#")[0]
        if not it["shown"] or not same_site(href, inv_url):
            continue
        score, why = score_vehicle_link(href, it["text"] or it["cardText"], it["region"], inv_url)
        if score >= MIN_SCORE and (href not in cands or cands[href]["score"] < score):
            cands[href] = {"url": href, "score": score, "heuristics": why, "text": (it["text"] or it["cardText"])[:80]}
    ranked = sorted(cands.values(), key=lambda c: -c["score"])  # stable: page order breaks ties
    log.info("vdp: %d candidates; top=%s", len(ranked), [(c["url"], c["score"]) for c in ranked[:3]])

    for c in ranked[:3]:
        budget.check("vdp")
        try:
            resp, how = navigate_ex(page, c["url"], log, via_click=True)  # CLICK the card link
        except Exception as e:
            attempts.append({**c, "rejected": f"nav-error:{type(e).__name__}"})
            continue
        block = detect_block(page, resp.status if resp else None)
        bad = f"blocked:{block}" if block else (f"http-{resp.status}" if resp and resp.status >= 400 else _looks_like_vdp(page, inv_url))
        attempts.append({**c, "nav": how, "rejected": bad})
        if bad is None:
            return result(True, "OK_LINK", vehicle=vehicle_info(page, "link", c["heuristics"]))
        if block:
            blocked_kinds.append(block)
        page.goto(inv_url, wait_until="domcontentloaded")  # back to inventory for the next try

    # Fallback: click the first vehicle card.
    try:
        page.goto(inv_url, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        card = page.locator(CARD_SELECTORS).first
        if card.count():
            target = card.locator("a[href]").first if card.locator("a[href]").count() else card
            if ensure_clickable(page, target, log):
                target.click(timeout=4000)
                page.wait_for_timeout(2500)
                bad = _looks_like_vdp(page, inv_url)
                attempts.append({"url": page.url, "source": "card-click", "rejected": bad})
                if bad is None:
                    return result(True, "OK_CARD_CLICK", vehicle=vehicle_info(page, "card-click", ["first-card-click"]))
    except Exception as e:
        attempts.append({"source": "card-click", "rejected": f"error:{type(e).__name__}"})
    if blocked_kinds:
        return result(False, "BLOCKED", max(set(blocked_kinds), key=blocked_kinds.count))
    return result(False, "NO_VEHICLE_FOUND")
