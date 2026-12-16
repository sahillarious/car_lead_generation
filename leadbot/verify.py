"""VERIFY stage: decide what a live submit achieved. Pure decision logic + thin page observers.

Verdict (exactly one):
  BLOCKED          a WAF page, a visible CAPTCHA challenge, a CAPTCHA error, or 401/403/429 on the lead call
                   (and fewer than 2 confirmation signals).
  FAILED_SUBMIT    validation errors are visible and there are fewer than 2 signals: the form was not accepted.
  CONFIRMED        2+ independent signals and no error text on screen.
  SUBMITTED_UNCONFIRMED  everything else (we clicked submit, but the site gave us less than 2 signals,
                   or signals conflict with visible error text).

Signals (each counts once):
  http_post_ok  a non-GET request CARRYING OUR LEAD DATA (the test email/phone) got 2xx, or a 301/302/303
                redirect (POST-redirect-GET), and its JSON body does not say success:false / error.
  thanks_text   NEW text (not on the page before the click) like "thank you / received / we'll contact you".
  thanks_url    the URL changed to a thank-you/confirm/success-style path.
  form_gone     the filled form was on screen before the click and is no longer there.
A POST that does not carry the lead (analytics, captcha verification) is never a signal: it is recorded in the
network summary only. That is what keeps a tracking beacon + a closing modal from reading as CONFIRMED.
"""
from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

from .models import BLOCKED, CONFIRMED, SUBMITTED_UNCONFIRMED

THANKS_RX = re.compile(
    r"thank(s| you)\b|we(?:'|’)?ll (?:be in touch|contact you|get back|reach out|call)|"
    r"(?:has|have) been (?:sent|submitted|received)|successfully (?:sent|submitted)|"
    r"(?:submission|request|message|inquiry|enquiry) (?:was )?(?:received|submitted|sent|successful)|"
    r"we(?:'|’)?ve received|received your|one of our \w+ (?:will|team)", re.I)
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
    body_ok: bool | None = None  # False if a JSON body says success:false / error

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


@dataclass
class Verdict:
    status: str
    reason: str
    signals: list[str]
    negatives: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "signals": self.signals, "negatives": self.negatives}


def post_ok(c: NetCall) -> bool:
    ok_status = 200 <= c.status < 300 or c.status in (301, 302, 303)
    return c.method.upper() != "GET" and c.carries_lead and ok_status and c.body_ok is not False


def evaluate(o: Observation) -> Verdict:
    """The whole decision, from an Observation. No browser needed (this is what the fixture tests drive)."""
    signals: list[str] = []
    if any(post_ok(c) for c in o.calls):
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

    errors = [ln for ln in o.new_lines if ERROR_RX.search(ln)][:5]
    lead_calls = [c for c in o.calls if c.carries_lead]
    block = o.page_block or o.challenge_widget
    if not block:
        bad = [c.status for c in lead_calls if c.status in (401, 403, 429)]
        if bad and not any(post_ok(c) for c in lead_calls):
            block = f"HTTP_{bad[0]}"
    if not block and any(CAPTCHA_TEXT_RX.search(ln) for ln in o.new_lines):
        block = "CAPTCHA_REQUIRED"
    neg = {k: v for k, v in (("errors", errors), ("blocked", block)) if v}

    if block and len(signals) < 2:
        return Verdict(BLOCKED, f"VERIFY: {block}", signals, neg)
    if errors and len(signals) < 2:
        return Verdict("FAILED_SUBMIT", "VALIDATION_ERRORS: " + "; ".join(errors[:2])[:150], signals, neg)
    if len(signals) >= 2 and not errors:
        return Verdict(CONFIRMED, f"{len(signals)} signals: {', '.join(signals)}", signals, neg)
    why = "conflicting: error text visible with signals" if errors else \
        (f"only {len(signals)} signal ({signals[0]})" if signals else "no confirmation signal seen")
    return Verdict(SUBMITTED_UNCONFIRMED, why, signals, neg)


# ---------------- observers (touch the page; used by the live path) ----------------
def _carries_lead(body: str) -> bool:
    return any(m in body for m in LEAD_MARKERS)


def _keys(body: str, content_type: str) -> list[str]:
    try:
        if "json" in content_type or body.lstrip().startswith("{"):
            data = json.loads(body)
            return sorted(data) if isinstance(data, dict) else []
    except Exception:
        pass
    if "multipart" in content_type:
        return sorted(set(re.findall(r'name="([^"]+)"', body)))
    return sorted(parse_qs(body, keep_blank_values=True))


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
            call = NetCall(req.method, resp.url, resp.status, req.resource_type, ct, len(raw), _keys(body, ct), _carries_lead(body))
            self._calls.append(call)
            if call.carries_lead and "json" in (resp.headers.get("content-type") or ""):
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

    def check_bodies(self, guard: Any = None) -> None:
        """Read each pending JSON body once (success:false / error means the site rejected the lead). Each read is
        bounded by `guard(label, seconds)`, a watchdog guard: response.json() has no timeout of its own."""
        while self._pending:
            call, resp = self._pending.pop(0)
            try:
                with (guard("response_body", BODY_GUARD_S) if guard else nullcontext()):
                    data = resp.json()
                if isinstance(data, dict) and (data.get("success") is False or data.get("error")
                                               or str(data.get("status", "")).lower() in ("error", "fail", "failed")):
                    call.body_ok = False
            except Exception:
                pass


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
    return Observation(
        calls=recorder.calls(), url_before=before_url, url_after=page.url,
        new_lines=sorted(page_lines(page) - before_lines), form_before=True, form_after=form_present(page, group_key),
        page_block=block, challenge_widget=widget)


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
    """Poll every `poll_ms` for up to `timeout_s`. Stops early on CONFIRMED (2+ signals, no errors) or on
    BLOCKED (a visible challenge or WAF page: we never try to solve it). Returns (verdict, observation, polls).
    `guard(label, seconds)` bounds each poll with the watchdog; `on_poll(polls, elapsed_s, obs)` lets the caller
    keep the latest observation; `before_poll(elapsed_s)` runs first in every poll (the caller takes its ~2 s screenshot
    there, ahead of anything that could stall). JSON response bodies are only read once `body_delay_s` has passed. A poll that raises (frame detached mid-navigation)
    is skipped, not fatal: the next poll tries again."""
    import time

    t0 = time.time()
    deadline, polls = t0 + timeout_s, 0
    obs = Observation(calls=recorder.calls(), url_before=before_url, url_after=before_url)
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
        verdict = evaluate(obs)
        if on_poll:
            on_poll(polls, time.time() - t0, obs)
        if verdict.status in (CONFIRMED, BLOCKED) or time.time() >= deadline:
            recorder.stop()
            return verdict, obs, polls
        page.wait_for_timeout(poll_ms)
