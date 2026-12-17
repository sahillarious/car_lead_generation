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
  http_post_ok  a non-GET request CARRYING OUR LEAD DATA (the test email/phone) got 2xx, or a 301/302/303
                redirect (POST-redirect-GET), and its JSON body does not say success:false / error.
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

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "signals": self.signals, "negatives": self.negatives,
                "evidence": self.evidence}


UI_ONLY_REASON = "UI-only confirmation, no lead POST seen"


def post_ok(c: NetCall) -> bool:
    ok_status = 200 <= c.status < 300 or c.status in (301, 302, 303)
    return c.method.upper() != "GET" and c.carries_lead and ok_status and not c.explicit_reject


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

    for sname in o.seen_signals:  # page-UI signals stay seen (a toast can vanish); http_post_ok never does: it is recomputed
        if sname != "http_post_ok" and sname not in signals:  # from the recorded calls every time, so a late JSON rejection still counts
            signals.append(sname)
    signals.sort(key=lambda n: SIGNAL_NAMES.index(n) if n in SIGNAL_NAMES else 99)
    evidence = signal_evidence(o)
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
        return Verdict(BLOCKED, f"VERIFY: {block}", signals, neg, evidence)
    if errors and len(signals) < 2:
        return Verdict("FAILED_SUBMIT", "VALIDATION_ERRORS: " + "; ".join(errors[:2])[:150], signals, neg, evidence)
    if len(signals) >= 2 and not errors:
        if "http_post_ok" in signals or "thanks_url" in signals:   # at least one signal that is not just page UI
            return Verdict(CONFIRMED, f"{len(signals)} signals: {', '.join(signals)}", signals, neg, evidence)
        return Verdict(SUBMITTED_UNCONFIRMED, UI_ONLY_REASON, signals, neg, evidence)
    why = "conflicting: error text visible with signals" if errors else \
        (f"only {len(signals)} signal ({signals[0]})" if signals else "no confirmation signal seen")
    return Verdict(SUBMITTED_UNCONFIRMED, why, signals, neg, evidence)


def signal_evidence(o: Observation) -> dict[str, Any]:
    """What the signals were made of (evidence only, never an input to the decision): the matched thank-you phrase, the
    pattern, where on screen it was found, the lead POST's response, and a note when body and page disagree."""
    ev: dict[str, Any] = {}
    for ln in o.new_lines:
        hit = next(((n, m.group(0)) for n, p in THANKS_PATTERNS if (m := re.search(p, ln, re.I))), None)
        if hit:
            ev["thanks_text"] = {"phrase": hit[1], "pattern": hit[0],
                                 "pattern_regex": dict(THANKS_PATTERNS)[hit[0]], "line": ln[:200],
                                 "where": o.line_where.get(ln, "page")}
            break
    lead = [c for c in o.calls if c.carries_lead]
    if lead:
        c = lead[-1]
        ev["lead_post"] = {"url": c.url.split("?")[0], "status": c.status, "content_type": c.resp_content_type,
                           "bytes": c.resp_bytes, "body_ok": c.body_ok, "body_snippet": c.body_snippet, "body_note": c.body_note}
        if c.body_ok is False and "thanks_text" in ev:
            ev["signals_conflict"] = ("the lead POST's response body looks like a failure while the page shows thank-you "
                                      "text; the verdict was decided by the signal rules, not by the body")
    if o.url_after != o.url_before:
        ev["url_after"] = o.url_after.split("?")[0]
    return ev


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
            call = NetCall(req.method, resp.url, resp.status, req.resource_type, ct, len(raw), _keys(body, ct), _carries_lead(body))
            self._calls.append(call)
            if call.carries_lead:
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
