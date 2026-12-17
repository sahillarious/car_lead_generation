"""Find the new-vehicle inventory page. Scoring is pure so it can be unit-tested."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urljoin, urlparse
from xml.etree import ElementTree

from playwright.sync_api import Page

from . import budget
from .timing import timed, timed_fn  # noqa: F401

# (regex, weight, label) applied to the URL path+query.
HREF_RULES: list[tuple[re.Pattern[str], float, str]] = [
    (re.compile(r"/(searchnew|search-new)(\.aspx|/|$|\?)", re.I), 6, "href:searchnew"),
    (re.compile(r"/new-inventory(/|$|\?|\.)", re.I), 6, "href:new-inventory"),
    (re.compile(r"/inventory/new(/|$|\?|\.)", re.I), 6, "href:inventory/new"),
    (re.compile(r"/new-vehicles?(/|$|\?|\.)", re.I), 6, "href:new-vehicles"),
    (re.compile(r"/new-cars?(/|$|\?|\.)", re.I), 5, "href:new-cars"),
    (re.compile(r"/(newcars?|newvehicles?|newinventory)(/|$|\?|\.)", re.I), 5, "href:newcars"),
    (re.compile(r"/new/?(index\.\w+)?(\?|$)", re.I), 4, "href:/new"),
    (re.compile(r"/inventory/?(index\.\w+)?(\?|$)", re.I), 2, "href:/inventory"),
    (re.compile(r"[?&](type|condition|vehicletype|inventorytype)=new\b", re.I), 3, "href:query=new"),
]
TEXT_RULES: list[tuple[re.Pattern[str], float, str]] = [
    (re.compile(r"\bnew (inventory|vehicles?|cars?)\b", re.I), 5, "text:new inventory/vehicles/cars"),
    (re.compile(r"\b(shop|browse|view|search) new\b", re.I), 5, "text:shop/view new"),
    (re.compile(r"\bnew (trucks?|suvs?|models?|[a-z]+ inventory)\b", re.I), 2, "text:new trucks/suvs"),
    (re.compile(r"^\s*new\s*$", re.I), 3, "text:exactly 'New'"),
    (re.compile(r"\binventory\b", re.I), 1, "text:inventory"),
]
# Anything matching these in text or href is not a new-inventory link.
EXCLUDE = re.compile(
    r"\b(used|pre-?owned|certified|cpo|trade|sell your|service|parts|finance|financing|"
    r"lease|careers?|privacy|accessibility|compare|specials?|coupons?|body ?shop)\b|"
    r"/(used|pre-?owned|certified|cpo|service|parts|finance|compare)[-/_.]|"
    r"(^|[/_-])(used|preowned|pre-owned)(-|/|$)",
    re.I,
)
REGION_BONUS = {"nav": 1.0, "header": 1.0, "footer": 0.5}
MIN_SCORE = 4.0
DEPTH_PENALTY = 1.0  # per path segment beyond 2
QUERY_PENALTY = 2.0  # per non-condition query param
QUERY_PENALTY_CAP = 6.0
CONDITION_PARAMS = {"type", "condition", "vehicletype", "inventorytype"}

COMMON_PATHS = [
    "/new-inventory/index.htm", "/new-inventory", "/inventory/new", "/new-vehicles/",
    "/searchnew.aspx", "/new-cars/", "/new", "/inventory", "/new-vehicles",
]


@dataclass
class Candidate:
    url: str
    text: str
    region: str
    score: float
    reasons: list[str] = field(default_factory=list)
    source: str = "homepage-links"


def _base(host: str) -> str:
    parts = host.lower().removeprefix("www.").split(".")
    return ".".join(parts[-2:])


def same_site(url: str, home: str) -> bool:
    return _base(urlparse(url).netloc) == _base(urlparse(home).netloc)


def score_link(text: str, href: str, region: str = "body") -> tuple[float, list[str]]:
    """Score one link as 'new-vehicle inventory'. Negative/zero => not a candidate."""
    text = " ".join((text or "").split())[:120]
    p = urlparse(href)
    if p.scheme not in ("http", "https"):
        return 0.0, ["not-http"]
    pathq = p.path + ("?" + p.query if p.query else "")
    if EXCLUDE.search(text) or EXCLUDE.search(pathq):
        return 0.0, ["excluded:used/service/etc"]
    score, reasons = 0.0, []
    # Only the strongest href rule and strongest text rule count (no double dipping).
    for rules, target in ((HREF_RULES, pathq), (TEXT_RULES, text)):
        hits = [(w, lab) for rx, w, lab in rules if rx.search(target)]
        if hits:
            w, lab = max(hits)
            score += w
            reasons.append(lab)
    if score == 0:
        return 0.0, []
    if region in REGION_BONUS:
        score += REGION_BONUS[region]
        reasons.append(f"region:{region}")
    depth = len([s for s in p.path.split("/") if s])
    if depth > 2:
        score -= DEPTH_PENALTY * (depth - 2)
        reasons.append(f"depth-penalty:{depth}")
    # Filtered/search-result URLs carry many params; the bare "new" condition param is fine.
    extra = [k for k in parse_qs(p.query) if k.lower() not in CONDITION_PARAMS]
    if extra:
        score -= min(QUERY_PENALTY * len(extra), QUERY_PENALTY_CAP)
        reasons.append(f"query-penalty:{len(extra)}")
    return round(score, 2), reasons


_LINKS_JS = """() => [...document.querySelectorAll('a[href]')].map(a => {
  const r = a.closest('nav') ? 'nav' : a.closest('header') ? 'header' : a.closest('footer') ? 'footer' : 'body';
  const t = (a.innerText || a.textContent || a.getAttribute('aria-label') || a.title || '').trim();
  return {href: a.href, text: t, region: r};
})"""


@timed_fn("inventory.links")
def candidates_from_page(page: Page, home_url: str) -> list[Candidate]:
    seen: dict[str, Candidate] = {}
    for item in page.evaluate(_LINKS_JS):
        href = item["href"].split("#")[0]
        if not href or not same_site(href, home_url):
            continue
        score, reasons = score_link(item["text"], href, item["region"])
        if score < MIN_SCORE:
            continue
        c = Candidate(href, item["text"][:80], item["region"], score, reasons)
        if href not in seen or seen[href].score < score:
            seen[href] = c
    return sorted(seen.values(), key=lambda c: -c.score)


@timed_fn("inventory.sitemap")
def candidates_from_sitemap(page: Page, home_url: str, log) -> list[Candidate]:
    """Fallback 1: sitemap.xml (follows one level of sitemap index)."""
    root = f"{urlparse(home_url).scheme}://{urlparse(home_url).netloc}"
    urls: list[str] = []

    def fetch(u: str) -> list[str]:
        try:
            r = page.context.request.get(u, timeout=10000)
            if not r.ok:
                return []
            tree = ElementTree.fromstring(r.body())
            return [e.text.strip() for e in tree.iter() if e.tag.endswith("loc") and e.text]
        except Exception as e:
            log.info("sitemap fetch failed %s: %s", u, e)
            return []

    top = fetch(urljoin(root, "/sitemap.xml"))
    for u in top[:6]:
        urls += fetch(u) if u.endswith(".xml") else [u]
    out = []
    for u in urls:
        s, why = score_link("", u)
        if s >= 4:
            out.append(Candidate(u, "", "sitemap", s, why, "sitemap"))
    return sorted(out, key=lambda c: -c.score)[:5]


def candidates_from_common_paths(home_url: str) -> list[Candidate]:
    """Fallback 2: short list of common paths (validated by actually loading them)."""
    root = f"{urlparse(home_url).scheme}://{urlparse(home_url).netloc}"
    return [Candidate(urljoin(root, p), "", "guess", 1.0 - i / 100, ["common-path"], "common-path")
            for i, p in enumerate(COMMON_PATHS)]


def pick_child_score(text: str, href: str) -> float:
    """Score a link revealed by opening a menu, as a new-inventory link (<=0 = unusable)."""
    score, _ = score_link(text, href, "nav")
    return score if score >= MIN_SCORE else 0.0


@timed_fn("inventory.check")
def _page_looks_ok(page: Page, resp, home_url: str) -> str | None:
    """Return a rejection reason, or None if the loaded page is a plausible inventory page."""
    from .browser import detect_block

    if resp is None:
        return "no-response"
    kind = detect_block(page, resp.status)  # 401/403/429 count as blocks, named when the page says who
    if kind:
        return f"blocked:{kind}"
    if resp.status >= 400:
        return f"http-{resp.status}"
    path = urlparse(page.url).path.strip("/")
    if not path and urlparse(home_url).path.strip("/") == "":
        return "redirected-to-homepage"
    if re.search(r"not found|404|page unavailable", page.title(), re.I):
        return "title-404"
    return None


def find_inventory(page: Page, home_url: str, ev) -> "StageResult":
    """INVENTORY stage: try ranked links, then sitemap, then common paths."""
    import time

    from .browser import navigate_ex
    from .models import StageResult

    t0 = time.time()
    log = ev.log
    attempts: list[dict] = []
    tried: set[str] = set()
    blocked_kinds: list[str] = []

    def result(ok: bool, reason: str, blocked: str | None = None, **detail) -> StageResult:
        detail["attempts"] = attempts
        return StageResult("INVENTORY", ok, reason, detail, blocked, round(time.time() - t0, 2),
                           ev.screenshot(page, "inventory"))

    groups = [("homepage-links", lambda: candidates_from_page(page, home_url)),
              ("sitemap", lambda: candidates_from_sitemap(page, home_url, log)),
              ("common-path", lambda: candidates_from_common_paths(home_url))]
    # The homepage links must be read while the homepage is still loaded.
    first = groups[0][1]()
    cache = {"homepage-links": first}
    for name, getter in groups:
        cands = cache.get(name) or getter()
        log.info("inventory: %s -> %d candidates %s", name, len(cands),
                 [(c.url, c.score) for c in cands[:3]])
        limit = 4 if name == "homepage-links" else 3 if name == "sitemap" else 5
        for c in cands[:limit]:
            if c.url in tried:
                continue
            budget.check("inventory")
            tried.add(c.url)
            from_home = c.source == "homepage-links"
            try:
                if from_home and attempts and same_site(page.url, home_url) and page.url.split("#")[0] != home_url.split("#")[0]:
                    navigate_ex(page, home_url, log)  # back on the homepage so the next link can be clicked
                resp, how = navigate_ex(page, c.url, log, via_click=from_home, pick_child=pick_child_score if from_home else None)  # homepage links are CLICKED
            except Exception as e:
                attempts.append({"url": c.url, "source": c.source, "rejected": f"nav-error:{type(e).__name__}"})
                continue
            bad = _page_looks_ok(page, resp, home_url)
            attempts.append({"url": c.url, "source": c.source, "score": c.score, "text": c.text,
                             "region": c.region, "heuristics": c.reasons, "nav": how, "landed": page.url, "rejected": bad})
            if bad is None:
                log.info("inventory: accepted %s (%s, %s)", page.url, c.source, c.reasons)
                return result(True, f"OK_{c.source.upper().replace('-', '_')}", url=page.url,
                              chosen={"url": c.url, "heuristics": c.reasons, "source": c.source})
            if bad.startswith("blocked:"):
                blocked_kinds.append(bad.split(":", 1)[1])
            log.info("inventory: rejected %s (%s)", c.url, bad)
    if blocked_kinds:  # nothing worked and at least one page was a block page
        return result(False, "BLOCKED", max(set(blocked_kinds), key=blocked_kinds.count))
    return result(False, "NO_INVENTORY_FOUND")
