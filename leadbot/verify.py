"""VERIFY stage: decide what a live submit achieved. Pure decision logic + thin page observers.

Verdict (exactly one):
  BLOCKED          a WAF page, a visible CAPTCHA challenge, a CAPTCHA error, or 401/403/429 on the lead call
                   (and fewer than 2 confirmation signals).
  FAILED_SUBMIT    validation errors are visible and there are fewer than 2 signals: the form was not accepted.
  CONFIRMED        2+ independent signals, at least one of them NOT just page UI (a lead-carrying POST that got 2xx/301/302/303,
                   or a thank-you URL), and no error text on screen.
  SUBMITTED_UNCONFIRMED  also: 2+ signals that are ALL page UI (thanks_text + form_gone) with no lead POST seen.
  SUBMITTED_UNCONFIRMED  everything else (we clicked submit, but the site gave us less than 2 signals,
                   or signals conflict with visible error text).

Signals (each counts once):
  http_post_ok  a LEAD POST got 2xx, or a 301/302/303 redirect (POST-redirect-GET), and its JSON body does not say
                success:false / error. A lead POST is a non-GET request that carries our lead data (the test
                email/phone), is form-shaped (urlencoded, multipart or JSON) and is not a tracker (image/* response,
                204, a GIF body, a ping/beacon request, a collect / beacon / pixel / ping / track / analytics / .gif URL;
                on a third-party host also a beacon-style endpoint such as /v1/t, /events, /identify, /batch). It may go
                to the dealer's own domain or to a third-party host (often the dealer's CRM); a third-party lead POST is
                named in the caveats. Analytics tags often echo the form's values, so "carries the lead" alone is not
                enough.
  thanks_text   NEW text (not on the page before the click) like "thank you / received / we'll contact you".
  thanks_url    the URL changed to a thank-you/confirm/success-style path.
  form_gone     the filled form was on screen before the click and is no longer there.
A POST that does not carry the lead (analytics, captcha verification) is never a signal: it is recorded in the
network summary only. That is what keeps a tracking beacon + a closing modal from reading as CONFIRMED.
"""
from __future__ import annotations

import dataclasses
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

from .models import BLOCKED, CONFIRMED, SUBMITTED_UNCONFIRMED

THANKS_PATTERNS = [  # (name, regex): the name is recorded as evidence of WHICH pattern matched
    ("thank_you", r"thank(?:s| you)\b"),
    ("well_contact_you", r"we(?:'|’)?ll (?:be in touch|contact you|get back|reach out|call)"),
    ("has_been_sent", r"(?:has|have) been (?:sent|submitted|received)"),
    ("successfully_sent", r"successfully (?:sent|submitted)"),
    ("submission_received", r"(?:submission|request|message|inquiry|enquiry) (?:was )?(?:received|submitted|sent|successful)"),
    ("weve_received", r"we(?:'|’)?ve received|received your"),
    ("one_of_our_team", r"one of our \w+ (?:will|team)"),
]
THANKS_RX = re.compile("|".join(p for _, p in THANKS_PATTERNS), re.I)
THANKS_URL_RX = re.compile(r"(?:^|[/_\-.?=&])(thank\w*|confirm\w*|success\w*|submitted|received|complete[d]?)(?:$|[/_\-.?=&])", re.I)
ERROR_RX = re.compile(
    r"(?:is|are) required|please (?:enter|provide|select|fill|correct|enter a valid)|invalid (?:email|phone|zip)|"
    r"(?:can(?:'|’)?t|cannot) be (?:blank|empty)|something went wrong|an error occurred|try again|submission failed", re.I)
CAPTCHA_TEXT_RX = re.compile(r"captcha|verify (?:that )?you(?:'| a)re (?:a )?human|are you a robot|robot", re.I)
LEAD_MARKERS = ("test@gmail.com", "test%40gmail.com", "8476543210", "847-654-3210", "847%2D654%2D3210", "%28847%29")


@dataclass
class NetCall:
    method: str
    url: str
    status: int
    resource_type: str = ""
    content_type: str = ""
    post_bytes: int = 0
    post_keys: list[str] = field(default_factory=list)  # field NAMES only: values are never stored
    carries_lead: bool = False
    body_ok: bool | None = None       # EVIDENCE ONLY: obvious success (True) / failure (False) markers in the response body
    explicit_reject: bool = False     # JSON body says success:false / error: the one body rule that stops http_post_ok counting
    resp_content_type: str = ""
    resp_bytes: int | None = None
    body_snippet: str = ""            # <= 200 chars, tags stripped, lead values redacted
    body_note: str = ""               # why no body was read: skipped (too large) / unavailable
    req_shape: str = ""               # request body shape: json | multipart | urlencoded | "" (anything else)
    lead_values: int | None = None    # how many of our 4 distinct values (first, last, email, phone) the body carried; None = not measured

    def summary(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d["url"] = self.url.split("?")[0]  # query strings can carry tokens
        return d


@dataclass
class Observation:
    calls: list[NetCall] = field(default_factory=list)
    url_before: str = ""
    url_after: str = ""
    new_lines: list[str] = field(default_factory=list)  # visible text lines that were not there before
    form_before: bool = True
    form_after: bool = True
    page_block: str | None = None       # detect_block() on the page after the click (WAF / challenge page)
    challenge_widget: str | None = None  # visible CAPTCHA challenge: RECAPTCHA / HCAPTCHA / TURNSTILE
    line_where: dict[str, str] = field(default_factory=dict)  # thank-you line -> "modal" | "page" | "iframe"
    seen_signals: list[str] = field(default_factory=list)     # signals seen in EARLIER polls (a toast can vanish): they stay seen


@dataclass
class Verdict:
    status: str
    reason: str
    signals: list[str]
    negatives: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)  # what each signal was made of; never changes the decision
    caveats: list[str] = field(default_factory=list)        # EVIDENCE ONLY: what weakens or qualifies the verdict

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "signals": self.signals, "caveats": self.caveats,
                "negatives": self.negatives, "evidence": self.evidence}


UI_ONLY_REASON = "UI-only confirmation, no lead POST seen"

# ---------------- which POST is the lead POST (pure) ----------------
_TRACKER_TOKENS = frozenset({"collect", "collector", "beacon", "beacons", "pixel", "pixels", "ping", "track", "tracking",
                             "tracker", "analytics", "telemetry"})
# Beacon-style endpoint names, checked on THIRD-PARTY hosts only (a dealer's own paths may legitimately use them).
_THIRD_PARTY_BEACON_TOKENS = frozenset({"event", "events", "identify", "batch", "capture", "metrics", "stats", "log", "logs",
                                        "rum", "pageview", "impression", "impressions", "conversion", "conversions", "tr"})
_IMAGE_PATH_RX = re.compile(r"\.(?:gif|png|jpe?g|webp)$", re.I)
_LEAD_API_RX = re.compile(r"(?:^|[/._\-])(?:leads?|inquir|enquir|forms?|submit|submission|contact|crm|adf|quote|prospect)", re.I)
_HOST_SPLIT_RX = re.compile(r"[.\-]+")   # subdomain labels: collect-us-west-2.tealiumiq.com -> collect
_PATH_SPLIT_RX = re.compile(r"[/.]+")    # path segments only: a vehicle slug like ...-gt-track-pack-... is ONE token
_SECOND_LEVEL = {"co", "com", "org", "net", "gov", "ac", "edu"}


def site_of(url: str) -> str:
    """Registrable domain, approximately: the last two host labels (three for co.uk / com.au style hosts); the whole host
    for an IP address or a single-label host. Enough to tell the dealer's own domain from a third-party tag."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    labels = host.split(".")
    if len(labels) < 3 or host.replace(".", "").isdigit():
        return host
    if labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


# A FIRST-PARTY POST to a logging / telemetry endpoint is not the lead POST, even if it echoes the lead (e.g.
# /api/LogConsumer/SaveCosnumerEvents). Path segments are split on / . - _ and camelCase; a token that is, or ends with, one of these
# words marks it. Matching is on tokens, so /api/loglead/save (a lead endpoint whose name merely starts with "log") is untouched.
_LOGGING_TOKENS = frozenset({"log", "logs", "logger", "logging", "event", "events", "telemetry", "metric", "metrics", "tracking",
                             "audit", "diagnostic", "diagnostics", "beacon", "analytics"})
_LOGGING_SUFFIXES = ("events", "telemetry", "metrics", "tracking")
_CAMEL_RX = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def logging_path_token(path: str) -> str:
    for seg in re.split(r"[/.\-_]+", _CAMEL_RX.sub("/", path)):
        t = seg.lower()
        if t in _LOGGING_TOKENS or (len(t) > 6 and t.endswith(_LOGGING_SUFFIXES)):
            return t
    return ""


_KEY_KINDS = {"first": re.compile(r"first|fname|given", re.I), "last": re.compile(r"last|lname|surname|family", re.I),
              "email": re.compile(r"e-?mail", re.I), "phone": re.compile(r"phone|mobile|\btel", re.I)}


def lead_value_count(c: "NetCall") -> int:
    """How many of our four distinct values (first name, last name, email, phone) this POST carried. Measured from the body
    at capture time (`lead_values`); for recordings made before that, estimated from the field NAMES in the request."""
    if c.lead_values is not None:
        return c.lead_values
    return sum(1 for rx in _KEY_KINDS.values() if any(rx.search(k) for k in c.post_keys))


def is_form_own_post(c: "NetCall", page_url: str) -> bool:
    """The form's own submit POST: a POST back to the page the form is on (what a form without a JS API does)."""
    return bool(page_url) and urlparse(c.url).path.rstrip("/") == urlparse(page_url).path.rstrip("/") \
        and site_of(c.url) == site_of(page_url)


def tracker_reason(c: NetCall) -> str:
    """Why this request looks like an analytics/ad beacon rather than a form submission ("" if it does not)."""
    rct = (c.resp_content_type or "").lower()
    if rct.startswith("image/"):
        return f"response is {rct.split(';')[0].strip()}"
    if c.status == 204:
        return "204 No Content (beacon-style response)"
    if c.body_snippet.startswith(("GIF8", "�PNG")):
        return "response body is a tiny image"
    if c.resource_type in ("ping", "beacon"):
        return f"{c.resource_type} request (sendBeacon / a ping)"
    u = urlparse(c.url)
    host = (u.hostname or "").lower()
    site = site_of(c.url)
    sub = host[: -len(site)].strip(".") if site and host.endswith(site) else ""
    hit = next((t for t in _HOST_SPLIT_RX.split(sub) + _PATH_SPLIT_RX.split(u.path.lower()) if t in _TRACKER_TOKENS), None)
    if hit:
        return f"tracker-looking URL ({hit})"
    if _IMAGE_PATH_RX.search(u.path):
        return "image path (" + u.path.rsplit("/", 1)[-1][:30] + ")"
    return ""


def _beacon_endpoint(c: NetCall) -> str:
    """Third-party hosts only: a one- or two-letter final path segment (/v1/t, /v1/i, /h ...) is how analytics SDKs name
    their beacon endpoints; a lead API names its resource."""
    u = urlparse(c.url)
    last = u.path.rstrip("/").rsplit("/", 1)[-1]
    if 0 < len(last) <= 2:
        return f"beacon-style endpoint (/{last})"
    hit = next((t for t in _PATH_SPLIT_RX.split(u.path.lower()) if t in _THIRD_PARTY_BEACON_TOKENS), None)
    return f"beacon-style endpoint ({hit})" if hit else ""


def form_shape(c: NetCall) -> str:
    if c.req_shape:
        return c.req_shape
    ct = (c.content_type or "").lower()
    return "json" if "json" in ct else "multipart" if "multipart/form-data" in ct else \
        "urlencoded" if "x-www-form-urlencoded" in ct else ""


def classify_post(c: NetCall, page_url: str = "") -> tuple[str, str]:
    """-> (kind, why), kind 'lead' | 'tracker' | 'other'. Only a 'lead' POST can make http_post_ok, and lead_post evidence
    always names a 'lead' POST. `page_url` is the page the form was on: its domain is the dealer's (first-party) domain."""
    if c.method.upper() == "GET" or not c.carries_lead:
        return "other", "does not carry the lead"
    tr = tracker_reason(c)
    if tr:
        return "tracker", tr
    shape = form_shape(c)
    if not shape:
        return "other", "not form-shaped (" + ((c.content_type or "no content type").split(";")[0] or "?") + ")"
    if page_url and site_of(c.url) and site_of(c.url) == site_of(page_url):
        if is_form_own_post(c, page_url):
            return "lead", f"first-party {shape} POST (the form's own submit)"
        log_tok = logging_path_token(urlparse(c.url).path)
        if log_tok:
            return "other", f"first-party POST to a logging/telemetry path ({log_tok})"
        n = lead_value_count(c)
        if n < 3:
            return "other", f"first-party POST carries only {n} of our 4 lead values"
        return "lead", f"first-party {shape} POST"
    beacon = _beacon_endpoint(c)
    if beacon:
        return "tracker", beacon
    u = urlparse(c.url)
    if _LEAD_API_RX.search((u.hostname or "") + u.path):
        return "lead", f"third-party {shape} POST to a lead API"
    return "lead", f"third-party {shape} POST"   # form-shaped, carries the lead, not a tracker: counts (it may be the CRM)


def is_lead_post(c: NetCall, page_url: str = "") -> bool:
    return classify_post(c, page_url)[0] == "lead"


def post_ok(c: NetCall, page_url: str = "") -> bool:
    ok_status = 200 <= c.status < 300 or c.status in (301, 302, 303)
    return ok_status and not c.explicit_reject and is_lead_post(c, page_url)


def evaluate(o: Observation) -> Verdict:
    """The whole decision, from an Observation. No browser needed (this is what the fixture tests drive)."""
    signals: list[str] = []
    if any(post_ok(c, o.url_before) for c in o.calls):
        signals.append("http_post_ok")
    new_text = "\n".join(o.new_lines)
    if THANKS_RX.search(new_text):
        signals.append("thanks_text")
    before_path = urlparse(o.url_before).path + "?" + urlparse(o.url_before).query
    after = urlparse(o.url_after)
    if o.url_after.split("#")[0] != o.url_before.split("#")[0] and THANKS_URL_RX.search(after.path + "?" + after.query) \
            and not THANKS_URL_RX.search(before_path):
        signals.append("thanks_url")
    if o.form_before and not o.form_after:
        signals.append("form_gone")

    for sname in o.seen_signals:  # page-UI signals stay seen (a toast can vanish); http_post_ok never does: it is recomputed
        if sname != "http_post_ok" and sname not in signals:  # from the recorded calls every time, so a late JSON rejection still counts
            signals.append(sname)
    signals.sort(key=lambda n: SIGNAL_NAMES.index(n) if n in SIGNAL_NAMES else 99)
    evidence = signal_evidence(o)
    cav = caveats(o)
    errors = [ln for ln in o.new_lines if ERROR_RX.search(ln)][:5]
    lead_calls = [c for c in o.calls if c.carries_lead and not tracker_reason(c)]   # a beacon's 403 is not a block
    block = o.page_block or o.challenge_widget
    if not block:
        bad = [c.status for c in lead_calls if c.status in (401, 403, 429)]
        if bad and not any(post_ok(c, o.url_before) for c in lead_calls):
            block = f"HTTP_{bad[0]}"
    if not block and any(CAPTCHA_TEXT_RX.search(ln) for ln in o.new_lines):
        block = "CAPTCHA_REQUIRED"
    neg = {k: v for k, v in (("errors", errors), ("blocked", block)) if v}

    if block and len(signals) < 2:
        return Verdict(BLOCKED, f"VERIFY: {block}", signals, neg, evidence, cav)
    if errors and len(signals) < 2:
        return Verdict("FAILED_SUBMIT", "VALIDATION_ERRORS: " + "; ".join(errors[:2])[:150], signals, neg, evidence, cav)
    if len(signals) >= 2 and not errors:
        if "http_post_ok" in signals or "thanks_url" in signals:   # at least one signal that is not just page UI
            return Verdict(CONFIRMED, f"{len(signals)} signals: {', '.join(signals)}", signals, neg, evidence, cav)
        return Verdict(SUBMITTED_UNCONFIRMED, UI_ONLY_REASON, signals, neg, evidence, cav)
    why = "conflicting: error text visible with signals" if errors else \
        (f"only {len(signals)} signal ({signals[0]})" if signals else "no confirmation signal seen")
    return Verdict(SUBMITTED_UNCONFIRMED, why, signals, neg, evidence, cav)


def pick_lead_post(o: Observation) -> NetCall | None:
    """The form's lead POST for evidence: the last one that counted (2xx/3xx), else the last lead POST whatever its
    status (a 404 is recorded, not hidden). Trackers that echo the lead are never picked."""
    leads = [c for c in o.calls if is_lead_post(c, o.url_before)]
    good = [c for c in leads if post_ok(c, o.url_before)]
    first = [c for c in (good or leads) if o.url_before and site_of(c.url) == site_of(o.url_before)]   # the dealer's own POST first
    return (first or good or leads or [None])[-1]


def signal_evidence(o: Observation) -> dict[str, Any]:
    """What the signals were made of (evidence only, never an input to the decision): the matched thank-you phrase, the
    pattern, where on screen it was found, the lead POST's response, the lead-carrying POSTs that were NOT counted (and
    why), and a note when body and page disagree."""
    ev: dict[str, Any] = {}
    for ln in o.new_lines:
        hit = next(((n, m.group(0)) for n, p in THANKS_PATTERNS if (m := re.search(p, ln, re.I))), None)
        if hit:
            ev["thanks_text"] = {"phrase": hit[1], "pattern": hit[0],
                                 "pattern_regex": dict(THANKS_PATTERNS)[hit[0]], "line": ln[:200],
                                 "where": o.line_where.get(ln, "page")}
            break
    c = pick_lead_post(o)
    if c is not None:
        ev["lead_post"] = {"url": c.url.split("?")[0], "status": c.status, "content_type": c.resp_content_type,
                           "bytes": c.resp_bytes, "body_ok": c.body_ok, "body_snippet": c.body_snippet, "body_note": c.body_note,
                           "why": classify_post(c, o.url_before)[1], "counted": post_ok(c, o.url_before)}
        if c.body_ok is False and "thanks_text" in ev:
            ev["signals_conflict"] = ("the lead POST's response body looks like a failure while the page shows thank-you "
                                      "text; the verdict was decided by the signal rules, not by the body")
    excluded, seen = [], set()
    for x in o.calls:
        kind, why = classify_post(x, o.url_before)
        key = (x.url.split("?")[0], x.status, why)
        if x.carries_lead and kind != "lead" and key not in seen:
            seen.add(key)
            excluded.append({"url": key[0], "status": x.status, "kind": kind, "why": why})
    if excluded:
        ev["not_counted_posts"] = excluded[:8]
    if o.url_after != o.url_before:
        ev["url_after"] = o.url_after.split("?")[0]
    return ev


def _navigated(o: Observation) -> bool:
    return bool(o.url_after) and o.url_after.split("#")[0] != o.url_before.split("#")[0]


def caveats(o: Observation) -> list[str]:
    """EVIDENCE ONLY (never an input to the verdict): plain-language notes on what weakens or qualifies the verdict,
    e.g. "form POST returned 404" or "lead POST not observed, page navigated away"."""
    out: list[str] = []
    leads = [c for c in o.calls if is_lead_post(c, o.url_before)]
    for c in leads:
        if not (200 <= c.status < 300 or c.status in (301, 302, 303)):
            out.append(f"form POST returned {c.status}")
        elif c.explicit_reject:
            out.append("form POST response rejected the lead (JSON success:false / error)")
    if not leads:
        out.append("lead POST not observed" + (", page navigated away" if _navigated(o) else ""))
    trackers = sorted({urlparse(c.url).hostname or "?" for c in o.calls if classify_post(c, o.url_before)[0] == "tracker"})
    if trackers:
        out.append("lead data also seen in tracker beacons, not counted (" + ", ".join(trackers[:3]) + ")")
    third = sorted({urlparse(c.url).hostname or "?" for c in leads if classify_post(c, o.url_before)[1].startswith("third-party")})
    if third:
        out.append("lead POST went to a third-party host (" + ", ".join(third[:3]) + ")")
    others = [c for c in o.calls if classify_post(c, o.url_before)[0] == "other" and c.carries_lead]
    for c in others[:2]:
        out.append(f"a POST carrying lead data was not counted: {classify_post(c, o.url_before)[1]} ({urlparse(c.url).hostname})")
    picked = pick_lead_post(o)
    if picked is not None and picked.body_note.startswith("unavailable"):
        out.append("lead POST response body unavailable" + (" (page navigated away)" if _navigated(o) else ""))
    if picked is not None and picked.body_ok is False:
        out.append("lead POST response body looks like a failure")
    return list(dict.fromkeys(out))


SIGNAL_NAMES = ("http_post_ok", "thanks_text", "thanks_url", "form_gone")
SETTLE_S = 1.5          # after CONFIRMED first shows, keep watching this long before finalizing
UI_ONLY_SETTLE_S = 6.0  # after a UI-only confirmation first shows, wait this long for the lead POST to appear


def all_signals_evidence(final_signals: list[str], first_seen: dict[str, float], last: Observation) -> dict[str, Any]:
    """EVIDENCE: every signal's state, consistent with the verdict (`fired` is exactly "in verdict.signals"), when it was first
    seen (seconds after the click) and its detail."""
    details = signal_evidence(last)
    out: dict[str, Any] = {}
    for name in SIGNAL_NAMES:
        entry: dict[str, Any] = {"fired": name in final_signals, "first_seen_s": first_seen.get(name)}
        if entry["fired"]:
            if name == "thanks_text" and "thanks_text" in details:
                entry.update(details["thanks_text"])
            if name == "thanks_url" and "url_after" in details:
                entry["url_after"] = details["url_after"]
            if name == "http_post_ok" and "lead_post" in details:
                entry["post"] = {k: details["lead_post"][k] for k in ("url", "status") if k in details["lead_post"]}
        out[name] = entry
    return out


# ---------------- observers (touch the page; used by the live path) ----------------
def _carries_lead(body: str) -> bool:
    return any(m in body for m in LEAD_MARKERS)


_FIRST_RX = re.compile(r'(?:"|=|\r\n\r\n)Test(?:"|&|\r\n|$)')
_LAST_RX = re.compile(r'(?:"|=|\r\n\r\n)Lead(?:"|&|\r\n|$)')
_FULL_RX = re.compile(r'(?:"|=|\r\n\r\n)Test(?: |\+|%20)Lead(?:"|&|\r\n|$)')


def count_lead_values(body: str) -> int:
    """How many of our four distinct values (first name, last name, email, phone) appear in a request body."""
    b = body
    email = any(m in b for m in ("test@gmail.com", "test%40gmail.com"))
    phone = any(m in b for m in ("8476543210", "847-654-3210", "847%2D654%2D3210", "%28847%29", "(847) 654-3210"))
    full = bool(_FULL_RX.search(b))
    return int(email) + int(phone) + int(full or bool(_FIRST_RX.search(b))) + int(full or bool(_LAST_RX.search(b)))


_KEY_OK_RX = re.compile(r"^[\x20-\x7e]{1,80}$")


def _shape_and_keys(body: str, content_type: str) -> tuple[str, list[str]]:
    """-> (shape, field NAMES) of a request body. Only form-shaped bodies (JSON, multipart, urlencoded) are parsed;
    anything else (protobuf, binary, plain text) gives shape "" and no keys, so captcha tokens or binary junk never
    land in the evidence as "keys". Names are printable and at most 80 chars."""
    ct = (content_type or "").lower()
    shape, keys = "", []
    if "json" in ct or body.lstrip()[:1] in ("{", "["):
        try:
            data = json.loads(body)
            shape, keys = "json", (list(data) if isinstance(data, dict) else [])
        except Exception:
            pass
    if not shape and "multipart/form-data" in ct:
        shape, keys = "multipart", re.findall(r'name="([^"]+)"', body)
    elif not shape and "x-www-form-urlencoded" in ct:
        shape, keys = "urlencoded", list(parse_qs(body, keep_blank_values=True))
    return shape, sorted({k for k in keys if isinstance(k, str) and _KEY_OK_RX.match(k)})[:80]


def _keys(body: str, content_type: str) -> list[str]:
    return _shape_and_keys(body, content_type)[1]


MAX_BODY_BYTES = 256 * 1024   # a lead response bigger than this is not read at all
SNIPPET_CHARS = 200
_FAIL_RX = re.compile(r"\b(error|errors|failed|failure|invalid|exception|unauthori[sz]ed|forbidden|denied|not saved)\b", re.I)
_OK_RX = re.compile(r"\b(success|successful|successfully|saved|thank you|received|submitted)\b", re.I)
_REDACT = [re.compile(re.escape(m), re.I) for m in LEAD_MARKERS] + [
    re.compile(r"\(?847\)?[\s.\-]*654[\s.\-]*3210"), re.compile(r"test inquiry - please disregard\.?", re.I),
    re.compile(r'(?<=")(?:Test|Lead)(?=")'), re.compile(r"test@gmail\.com", re.I)]


def sanitize_snippet(text: str) -> str:
    """Short, single-line, tag-free, with every lead value replaced by [lead-value]: a response often echoes the form."""
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    t = re.sub(r"<[^>]+>", " ", t)
    for rx in _REDACT:
        t = rx.sub("[lead-value]", t)
    return re.sub(r"\s+", " ", t).strip()[:SNIPPET_CHARS]


_ID_KEY_RX = re.compile(r"^(id|guid|uuid)$|(lead|submission|request|confirmation|internal|record|ticket|contact|inquiry|enquiry)_?(id|guid|uuid|number)$")


def analyze_body(text: str, content_type: str) -> tuple[bool | None, bool]:
    """-> (body_ok, explicit_reject). body_ok is EVIDENCE: True/False on obvious markers, else None.
    explicit_reject is the one narrow rule that has always stopped http_post_ok from counting: a JSON object that says
    success:false / error / status error|fail. Evidence-only True: an explicit success flag, or an ID-like field with a value."""
    if "json" in content_type or text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if isinstance(data, dict):
            d = {str(k).lower(): v for k, v in data.items()}
            reject = d.get("success") is False or bool(d.get("error")) or str(d.get("status", "")).lower() in ("error", "fail", "failed")
            if reject:
                return False, True
            if d.get("errors") or d.get("isvalid") is False or d.get("issuccess") is False:
                return False, False
            if d.get("success") is True or d.get("issuccess") is True or str(d.get("status", "")).lower() in ("ok", "success", "saved", "submitted"):
                return True, False
            if any(_ID_KEY_RX.search(k) and v not in (None, "", 0, False, [], {}) and not isinstance(v, (dict, list)) for k, v in d.items()):
                return True, False  # an ID-like field (leadId, id, ...) came back: the site created a record (evidence only)
            return None, False
    t = sanitize_snippet(text) if "<" in text else text
    if _FAIL_RX.search(t[:2000]):
        return False, False
    return (True if _OK_RX.search(t[:2000]) else None), False


class NetworkRecorder:
    """Attach BEFORE clicking submit, to the browser CONTEXT (so POSTs from iframes/popups are seen). Collects non-GET
    responses. Each one becomes a NetCall THE MOMENT it arrives (no body is read there), is handed to `sink` (the run
    writes it to network_events.jsonl straight away) and is kept in plain Python, so calls() never touches the browser
    and still works while a Playwright call is blocked. Response bodies are read by check_bodies(), at most once per
    call, from the poll loop under a watchdog guard."""

    def __init__(self, page: Any, sink: Any = None) -> None:
        self._page, self._sink = page, sink
        self._calls: list[NetCall] = []
        self._pending: list[tuple[NetCall, Any]] = []  # lead-carrying JSON responses whose body is not read yet
        page.on("response", self._on)

    def _on(self, resp: Any) -> None:
        try:
            req = resp.request
            if req.method.upper() == "GET":
                return
            raw = req.post_data_buffer or b""
            body = raw.decode("utf-8", "replace")
            ct = req.headers.get("content-type") or ""
            shape, keys = _shape_and_keys(body, ct)
            call = NetCall(req.method, resp.url, resp.status, req.resource_type, ct, len(raw), keys, _carries_lead(body),
                           req_shape=shape, lead_values=count_lead_values(body))
            try:  # response headers are already in hand (no browser round trip): a tracker is recognisable right away
                h = resp.headers
                call.resp_content_type = h.get("content-type") or ""
                if (h.get("content-length") or "").isdigit():
                    call.resp_bytes = int(h["content-length"])
            except Exception:
                pass
            self._calls.append(call)
            if call.carries_lead and not tracker_reason(call):   # a beacon's 43-byte GIF is not worth a browser call
                self._pending.append((call, resp))
            if self._sink:
                self._sink(call.summary())
        except Exception:
            pass

    def stop(self) -> None:
        try:
            self._page.remove_listener("response", self._on)
        except Exception:
            pass

    def calls(self) -> list[NetCall]:
        return list(self._calls)

    def has_pending(self) -> bool:
        return bool(self._pending)

    def check_bodies(self, guard: Any = None) -> None:
        """Read the lead POST's response body once per call: size-capped (skipped when content-length is over
        MAX_BODY_BYTES, truncated otherwise) and bounded by `guard(label, seconds)`, a watchdog guard, because
        response.body() has no timeout of its own. Fills body_ok / snippet as EVIDENCE; only `explicit_reject` (a JSON
        success:false) can change what http_post_ok means."""
        while self._pending:
            call, resp = self._pending.pop(0)
            try:
                call.resp_content_type = resp.headers.get("content-type") or ""
                n = int(resp.headers.get("content-length") or -1)
            except Exception:
                n = -1
            if n > MAX_BODY_BYTES:
                call.resp_bytes, call.body_note = n, f"skipped: content-length {n} is over the {MAX_BODY_BYTES}-byte cap"
                continue
            try:
                with (guard("response_body", BODY_GUARD_S) if guard else nullcontext()):
                    raw = resp.body()
            except Exception as e:  # e.g. a redirect response has no body
                call.body_note = f"unavailable: {type(e).__name__}"
                continue
            call.resp_bytes = len(raw)
            text = raw[:MAX_BODY_BYTES].decode("utf-8", "replace")
            call.body_snippet = sanitize_snippet(text)
            call.body_ok, call.explicit_reject = analyze_body(text, call.resp_content_type)


BODY_GUARD_S = 6.0
CALL_GUARD_S = 8.0


_LINES_JS = "() => (document.body ? document.body.innerText : '').split('\\n').map(s => s.trim()).filter(s => s.length > 2 && s.length < 300)"
_CHALLENGE_JS = """() => { const out = [];
  const shown = e => { const r = e.getBoundingClientRect();
    if (r.width < 200 || r.height < 200 || r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) return false;
    for (let n = e; n && n.nodeType === 1; n = n.parentElement) { const s = getComputedStyle(n);
      if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) < 0.1) return false; }
    return true; };
  for (const f of document.querySelectorAll('iframe')) { const s = (f.src || '').toLowerCase();
    if (!shown(f)) continue;   // an invisible reCAPTCHA keeps its bframe off-screen / transparent until it needs a human
    if (/recaptcha\\/api2\\/bframe|recaptcha\\/enterprise\\/bframe/.test(s)) out.push('RECAPTCHA');
    else if (/hcaptcha\\.com.*challenge|hcaptcha-challenge/.test(s)) out.push('HCAPTCHA');
    else if (/challenges\\.cloudflare\\.com/.test(s)) out.push('TURNSTILE'); }
  return out; }"""


FRAME_EVAL_TIMEOUT_MS = 3000


def _frame_eval(fr: Any, js: str) -> Any:
    """evaluate() has no timeout, locator.evaluate() does: a frame that is mid-navigation raises instead of blocking."""
    return fr.locator(":root").evaluate(js, timeout=FRAME_EVAL_TIMEOUT_MS)


def page_lines(page: Any) -> set[str]:
    lines: set[str] = set()
    for fr in page.frames:
        try:
            lines.update(_frame_eval(fr, _LINES_JS))
        except Exception:
            continue
    return lines


_MODAL_TEXT_JS = """() => { const out = new Set();
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 50 && r.height > 50 && s.display !== 'none' && s.visibility !== 'hidden'; };
  const cands = new Set(document.querySelectorAll('[role=dialog],[aria-modal=true],dialog'));
  for (const e of document.body ? document.body.querySelectorAll('*') : []) { if (getComputedStyle(e).position === 'fixed') cands.add(e); }
  for (const c of cands) if (shown(c)) for (const l of (c.innerText || '').split('\\n')) { const t = l.trim(); if (t) out.add(t); }
  return [...out]; }"""


def locate_lines(page: Any, lines: list[str]) -> dict[str, str]:
    """Where on screen each line was found: 'iframe' (a child frame), 'modal' (inside a dialog / fixed-position
    container of the main frame) or 'page'. Evidence only."""
    out: dict[str, str] = {}
    for fr in page.frames:
        try:
            here = set(_frame_eval(fr, _LINES_JS))
            modal = set(_frame_eval(fr, _MODAL_TEXT_JS)) if fr == page.main_frame else set()
        except Exception:
            continue
        for ln in lines:
            if ln in here and ln not in out:
                out[ln] = "iframe" if fr != page.main_frame else ("modal" if ln in modal else "page")
    return out


def form_present(page: Any, group_key: tuple) -> bool:
    from .form import _gkey, scan_frames

    return any(_gkey(c) == group_key for c in scan_frames(page))


def read_observation(page: Any, recorder: "NetworkRecorder", before_url: str, before_lines: set[str],
                     group_key: tuple, guard: Any = None, read_bodies: bool = True) -> Observation:
    """Snapshot of what changed since the click. Never sleeps. Text, challenge and form checks span ALL
    frames, so an iframe form's thank-you text / disappearance is seen."""
    from .browser import EMBEDDED_WIDGET_KINDS, detect_block

    widget = None
    for fr in page.frames:
        try:
            found = _frame_eval(fr, _CHALLENGE_JS)
            widget = widget or (found[0] if found else None)
        except Exception:
            continue
    if read_bodies:
        recorder.check_bodies(guard)
    with (guard("page_content", CALL_GUARD_S) if guard else nullcontext()):
        block = detect_block(page, None)
    if block in EMBEDDED_WIDGET_KINDS:  # an embedded reCAPTCHA badge is not a block; a visible challenge is (widget above)
        block = None
    new_lines = sorted(page_lines(page) - before_lines)
    where: dict[str, str] = {}
    hits = [ln for ln in new_lines if THANKS_RX.search(ln)]
    if hits:
        try:
            where = locate_lines(page, hits)
        except Exception:
            pass
    return Observation(
        calls=recorder.calls(), url_before=before_url, url_after=page.url,
        new_lines=new_lines, form_before=True, form_after=form_present(page, group_key),
        page_block=block, challenge_widget=widget, line_where=where)


def observe(page: Any, recorder: "NetworkRecorder", before_url: str, before_lines: set[str],
            group_key: tuple, settle_ms: int = 3500) -> Observation:
    """One-shot variant (fixed settle). The live path uses wait_for_verdict instead."""
    page.wait_for_timeout(settle_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:
        pass
    recorder.stop()
    return read_observation(page, recorder, before_url, before_lines, group_key)


POLL_MS = 250
POLL_TIMEOUT_S = 15.0


def wait_for_verdict(page: Any, recorder: "NetworkRecorder", before_url: str, before_lines: set[str], group_key: tuple,
                     poll_ms: int = POLL_MS, timeout_s: float = POLL_TIMEOUT_S, guard: Any = None,
                     on_poll: Any = None, before_poll: Any = None, body_delay_s: float = 0.0) -> tuple[Verdict, Observation, int]:
    """Poll every `poll_ms`, at most `timeout_s`. The verdict is only finalized after a settle window, never on the first poll:
      * CONFIRMED showing   -> keep watching SETTLE_S more, then finalize from everything seen;
      * UI-only confirmation (thank-you text + form gone, no lead POST yet) -> wait up to UI_ONLY_SETTLE_S for the POST, which
        turns it into CONFIRMED if it arrives with a 2xx/3xx; otherwise it stays SUBMITTED_UNCONFIRMED;
      * BLOCKED (a visible challenge / WAF page: we never try to solve it) -> finalize at once;
      * anything else -> keep polling until the timeout.
    The final verdict is computed from ALL signals seen in any poll (a toast can disappear), so verdict.json is self-consistent.
    `guard(label, seconds)` bounds each poll with the watchdog; `before_poll(elapsed_s)` runs first in every poll (the ~2 s
    screenshot); `on_poll(polls, elapsed_s, obs)` keeps the latest observation; JSON bodies are read once `body_delay_s` has
    passed and always before the final verdict. A poll that raises (frame detached mid-navigation) is skipped."""
    import time

    t0 = time.time()
    deadline, polls = t0 + timeout_s, 0
    acc_lines: set[str] = set()
    first_seen: dict[str, float] = {}
    obs = Observation(calls=recorder.calls(), url_before=before_url, url_after=before_url)
    settle_until: float | None = None
    kind = None
    while True:
        polls += 1
        elapsed = time.time() - t0
        if before_poll:
            before_poll(elapsed)
        try:
            with (guard("poll", CALL_GUARD_S * 2) if guard else nullcontext()):
                obs = read_observation(page, recorder, before_url, before_lines, group_key, guard, elapsed >= body_delay_s)
        except Exception:
            obs = Observation(calls=recorder.calls(), url_before=before_url, url_after=before_url)
        acc_lines |= set(obs.new_lines)
        obs = dataclasses.replace(obs, new_lines=sorted(acc_lines), seen_signals=sorted(first_seen))
        verdict = evaluate(obs)
        for sname in verdict.signals:
            first_seen.setdefault(sname, round(elapsed, 2))
        now = time.time()
        if verdict.status == BLOCKED or now >= deadline:
            final = True
        else:
            new_kind = CONFIRMED if verdict.status == CONFIRMED else ("ui_only" if verdict.reason == UI_ONLY_REASON else None)
            if new_kind is None:
                settle_until, final = None, False
            else:
                if settle_until is None:
                    settle_until = min(now + (SETTLE_S if new_kind == CONFIRMED else UI_ONLY_SETTLE_S), deadline)
                elif new_kind == CONFIRMED and kind == "ui_only":  # the POST arrived: only the short window is left
                    settle_until = min(settle_until, now + SETTLE_S)
                final = now >= settle_until
            kind = new_kind
        if final and recorder.has_pending():  # the lead response body is evidence we always want before we stop
            try:
                recorder.check_bodies(guard)
            except Exception:
                pass
            obs = dataclasses.replace(obs, calls=recorder.calls())
            verdict = evaluate(obs)
            for sname in verdict.signals:
                first_seen.setdefault(sname, round(time.time() - t0, 2))
        if on_poll:
            on_poll(polls, time.time() - t0, obs)
        if final:
            verdict.evidence["all_signals"] = all_signals_evidence(verdict.signals, first_seen, obs)
            recorder.stop()
            return verdict, obs, polls
        page.wait_for_timeout(poll_ms)
