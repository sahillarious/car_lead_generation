"""Offline tests for the VERIFY decision logic (pure table) and an end-to-end mock lead form
(served through page.route; nothing leaves the machine) plus the submission ledger."""
import json
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot import ledger
from leadbot.form import _gkey, fill_form, scan_frames
from leadbot.models import BLOCKED, CONFIRMED, SUBMITTED_UNCONFIRMED
from leadbot.verify import NetCall, NetworkRecorder, Observation, evaluate, observe, page_lines

LOG = logging.getLogger("t")
LEAD_POST = NetCall("POST", "https://crm.example/lead", 200, "xhr", "application/json", 90, ["email", "phone"], True)
ANALYTICS = NetCall("POST", "https://www.google-analytics.com/collect", 200, "ping", "", 10, [], False)


def obs(**kw):
    base = dict(url_before="https://d.test/vdp", url_after="https://d.test/vdp", form_before=True, form_after=True)
    base.update(kw)
    return Observation(**base)


# ------------------------- pure decision table -------------------------
def test_two_signals_confirm():
    v = evaluate(obs(calls=[LEAD_POST], new_lines=["Thank you! We'll be in touch."]))
    assert v.status == CONFIRMED and v.signals == ["http_post_ok", "thanks_text"]


def test_all_four_signals():
    v = evaluate(obs(calls=[LEAD_POST], new_lines=["Thanks for your request"], url_after="https://d.test/thank-you", form_after=False))
    assert v.status == CONFIRMED and len(v.signals) == 4


def test_one_signal_is_unconfirmed():
    v = evaluate(obs(calls=[LEAD_POST]))
    assert v.status == SUBMITTED_UNCONFIRMED and v.signals == ["http_post_ok"]


def test_zero_signals_is_unconfirmed_not_failed():
    v = evaluate(obs())
    assert v.status == SUBMITTED_UNCONFIRMED and v.signals == [] and "no confirmation" in v.reason


def test_analytics_post_plus_closing_form_is_not_confirmed():
    v = evaluate(obs(calls=[ANALYTICS], form_after=False))
    assert v.status == SUBMITTED_UNCONFIRMED and v.signals == ["form_gone"]


def test_post_with_success_false_body_is_not_a_signal():
    bad = NetCall("POST", "https://crm.example/lead", 200, "xhr", "application/json", 90, [], True, explicit_reject=True)
    assert evaluate(obs(calls=[bad], form_after=False)).signals == ["form_gone"]


def test_redirect_after_post_counts():
    redir = NetCall("POST", "https://d.test/lead", 302, "document", "application/x-www-form-urlencoded", 80, [], True, lead_values=4)
    v = evaluate(obs(calls=[redir], url_after="https://d.test/thank-you?id=1"))
    assert v.status == CONFIRMED and "thanks_url" in v.signals


@pytest.mark.parametrize("path,hit", [("/thank-you", True), ("/thanks/", True), ("/confirmation", True), ("/contact-success", True),
                                      ("/lead?status=submitted", True), ("/present", False), ("/vehicle/2026-trax", False)])
def test_thanks_url_pattern(path, hit):
    v = evaluate(obs(url_after="https://d.test" + path))
    assert ("thanks_url" in v.signals) is hit


def test_url_signal_needs_a_change():
    v = evaluate(obs(url_before="https://d.test/thank-you", url_after="https://d.test/thank-you"))
    assert "thanks_url" not in v.signals


def test_validation_errors_without_signals_fail_submit():
    v = evaluate(obs(new_lines=["Email is required", "Please enter a valid phone"]))
    assert v.status == "FAILED_SUBMIT" and "VALIDATION_ERRORS" in v.reason


def test_errors_conflicting_with_two_signals_never_confirm():
    v = evaluate(obs(calls=[LEAD_POST], form_after=False, new_lines=["An error occurred, try again"]))
    assert v.status == SUBMITTED_UNCONFIRMED and "conflicting" in v.reason


@pytest.mark.parametrize("kw,kind", [
    (dict(page_block="CLOUDFLARE"), "CLOUDFLARE"),
    (dict(page_block="AKAMAI"), "AKAMAI"),
    (dict(challenge_widget="RECAPTCHA"), "RECAPTCHA"),
    (dict(calls=[NetCall("POST", "https://crm/lead", 403, "xhr", "", 9, [], True)]), "HTTP_403"),
    (dict(calls=[NetCall("POST", "https://crm/lead", 429, "xhr", "", 9, [], True)]), "HTTP_429"),
    (dict(new_lines=["Please complete the CAPTCHA to continue"]), "CAPTCHA_REQUIRED"),
])
def test_blocks_are_named(kw, kind):
    v = evaluate(obs(**kw))
    assert v.status == BLOCKED and v.reason == f"VERIFY: {kind}"


def test_block_signature_does_not_override_two_real_signals():
    v = evaluate(obs(calls=[LEAD_POST], new_lines=["Thank you!"], challenge_widget="RECAPTCHA"))
    assert v.status == CONFIRMED


def test_unrelated_403_does_not_block():
    other = NetCall("POST", "https://ads.example/x", 403, "xhr", "", 5, [], False)
    assert evaluate(obs(calls=[other])).status == SUBMITTED_UNCONFIRMED


# ------------------------- mock lead form, real browser -------------------------
HOME = "http://dealer.test/"
PAGE = """<html><body>
<p>Questions? We'll contact you about financing any time.</p>
<form id="f" action="/lead-post" method="post"><input name="firstName"><input name="lastName"><input type="email" name="email">
<input type="tel" name="phone"><button type="submit">Check Availability</button></form><div id="msg"></div>
<script>
const mode = new URLSearchParams(location.search).get('mode');
const f = document.getElementById('f'), msg = document.getElementById('msg');
const data = () => JSON.stringify(Object.fromEntries(new FormData(f)));
if (mode !== 'redirect') f.onsubmit = async e => { e.preventDefault();
  if (mode === 'analytics_only') { await fetch('/collect', {method: 'POST', body: 't=event'}); f.style.display = 'none'; return; }
  const r = await fetch('/api/lead?mode=' + mode, {method: 'POST', headers: {'content-type': 'application/json'}, body: data()});
  if (mode === 'ok') { msg.textContent = "Thank you! We'll be in touch shortly."; f.style.display = 'none'; }
  else if (mode === 'hide_only' || mode === 'ok_but_false') f.style.display = 'none';
  else if (mode === 'invalid') msg.textContent = 'Email is required';
  else if (mode === 'captcha_text') msg.textContent = 'Please complete the captcha';
  else if (mode === 'challenge') document.body.insertAdjacentHTML('beforeend', '<iframe src="/recaptcha/api2/bframe" style="width:400px;height:580px"></iframe>');
};
</script></body></html>"""


def serve(route):
    req = route.request
    url = req.url
    if req.method == "GET" and url.startswith(HOME + "thank-you"):
        return route.fulfill(status=200, content_type="text/html", body="<html><h1>Thank you!</h1><p>We received your request.</p></html>")
    if req.method == "GET" and "recaptcha" in url:
        return route.fulfill(status=200, content_type="text/html", body="<html>challenge</html>")
    if req.method == "GET":
        return route.fulfill(status=200, content_type="text/html", body=PAGE)
    if url.startswith(HOME + "lead-post"):
        return route.fulfill(status=200, content_type="text/html", body="<script>location.replace('/thank-you')</script>")
    if url.startswith(HOME + "collect"):
        return route.fulfill(status=200, body="ok")
    mode = url.split("mode=")[-1]
    if mode == "forbidden":
        return route.fulfill(status=403, content_type="text/html", body="Sorry, you have been blocked cloudflare")
    if mode == "invalid":
        return route.fulfill(status=422, content_type="application/json", body='{"success": false, "error": "email required"}')
    if mode == "ok_but_false":
        return route.fulfill(status=200, content_type="application/json", body='{"success": false}')
    return route.fulfill(status=200, content_type="application/json", body='{"success": true}')


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def submit_and_judge(browser, mode):
    pg = browser.new_page()
    pg.route("http://dealer.test/**", serve)
    pg.goto(f"{HOME}?mode={mode}")
    form = scan_frames(pg)[0]
    fill_form(pg, form, None, LOG)
    key, url, lines = _gkey(form), pg.url, page_lines(pg)
    rec = NetworkRecorder(pg)
    pg.get_by_role("button", name="Check Availability").click()   # the mock only; no real site is touched
    o = observe(pg, rec, url, lines, key, settle_ms=800)
    return evaluate(o), o


def test_mock_confirmed_three_signals_and_preexisting_text_ignored(browser):
    v, o = submit_and_judge(browser, "ok")
    assert v.status == CONFIRMED and set(v.signals) == {"http_post_ok", "thanks_text", "form_gone"}
    assert not any("financing" in ln for ln in o.new_lines)  # "we'll contact you" footer was there before the click
    lead = next(c for c in o.calls if c.carries_lead)
    assert lead.post_keys == ["email", "firstName", "lastName", "phone"] and "test@gmail.com" not in json.dumps(lead.summary())


def test_mock_silent_success_is_unconfirmed(browser):
    # the site accepted the POST (200) but showed nothing: one signal only
    v, _ = submit_and_judge(browser, "silent")
    assert v.status == SUBMITTED_UNCONFIRMED and v.signals == ["http_post_ok"]


def test_mock_post_ok_and_form_hidden_is_two_signals(browser):
    v, _ = submit_and_judge(browser, "hide_only")
    assert v.status == CONFIRMED and set(v.signals) == {"http_post_ok", "form_gone"}


def test_mock_server_says_success_false_but_ui_hides_form(browser):
    v, _ = submit_and_judge(browser, "ok_but_false")
    assert v.status == SUBMITTED_UNCONFIRMED and v.signals == ["form_gone"]


def test_mock_analytics_beacon_and_hidden_form_is_not_confirmed(browser):
    v, o = submit_and_judge(browser, "analytics_only")
    assert v.status == SUBMITTED_UNCONFIRMED and v.signals == ["form_gone"] and not any(c.carries_lead for c in o.calls)


def test_mock_validation_error(browser):
    v, _ = submit_and_judge(browser, "invalid")
    assert v.status == "FAILED_SUBMIT"


def test_mock_403_on_lead_call_is_blocked(browser):
    v, _ = submit_and_judge(browser, "forbidden")
    assert v.status == BLOCKED and v.reason == "VERIFY: HTTP_403"


def test_mock_visible_recaptcha_challenge_is_blocked(browser):
    v, _ = submit_and_judge(browser, "challenge")
    assert v.status == BLOCKED and v.reason == "VERIFY: RECAPTCHA"


def test_mock_captcha_error_text_is_blocked(browser):
    v, _ = submit_and_judge(browser, "captcha_text")
    assert v.status == BLOCKED and "CAPTCHA_REQUIRED" in v.reason


def test_mock_post_redirect_get_to_thank_you(browser):
    v, _ = submit_and_judge(browser, "redirect")
    assert v.status == CONFIRMED and {"http_post_ok", "thanks_url", "thanks_text"} <= set(v.signals)


# ------------------------- ledger -------------------------
def test_ledger_refuses_second_live_submit_and_allows_override(tmp_path):
    path = tmp_path / "submitted.json"
    ledger.check("https://www.example-dealer.com/", path)                     # empty ledger: fine
    ledger.record_attempt("https://www.example-dealer.com/", "runs/x", path)
    ledger.record_outcome("https://www.example-dealer.com/", "CONFIRMED", "2 signals", path)
    with pytest.raises(ledger.ResubmitRefused, match="already submitted"):
        ledger.record_attempt("https://example-dealer.com/vdp", "runs/y", path)  # www/no-www/path: same domain
    ledger.record_attempt("https://example-dealer.com/", "runs/y", path, allow_resubmit=True)
    entry = ledger.load(path)["domains"]["example-dealer.com"]
    assert [a["resubmit"] for a in entry["attempts"]] == [False, True] and entry["attempts"][0]["status"] == "CONFIRMED"


def test_ledger_entry_exists_before_outcome_is_known(tmp_path):
    path = tmp_path / "s.json"
    ledger.record_attempt("https://a.com", "runs/a", path)   # crash right after the click: still recorded
    assert ledger.load(path)["domains"]["a.com"]["attempts"][0]["status"] is None
    with pytest.raises(ledger.ResubmitRefused):
        ledger.check("https://a.com", path)


def test_ledger_other_domains_unaffected(tmp_path):
    path = tmp_path / "s.json"
    ledger.record_attempt("https://a.com", "r", path)
    ledger.check("https://b.com", path)


def test_live_run_is_refused_before_any_browser_launch_when_domain_is_in_ledger(tmp_path, monkeypatch):
    from pathlib import Path

    from leadbot import pipeline
    from leadbot.pipeline import run
    path = tmp_path / "submitted.json"
    ledger.record_attempt("https://www.example-dealer.com/", "runs/x", path)
    with pytest.raises(SystemExit, match="REFUSED.*already submitted"):
        run("https://www.example-dealer.com/", True, False, None, Path(tmp_path), ledger_path=path)

    class Launched(Exception):
        pass

    def boom(*a, **k):
        raise Launched()
    monkeypatch.setattr(pipeline.browser, "open_page", boom)
    with pytest.raises(Launched):  # with the override the ledger lets the run proceed to launching a browser
        run("https://www.example-dealer.com/", True, False, None, Path(tmp_path), allow_resubmit=True, ledger_path=path)


def test_dry_run_never_touches_the_ledger(tmp_path):
    import inspect

    from leadbot import pipeline
    assert "record_attempt" not in inspect.getsource(pipeline)  # only submit.py records, and only right before the click


# ---- ledger: refuse only when a lead may exist ----
def _attempt(path, status, reason=""):
    ledger.record_attempt("https://a.com", "runs/a", path)
    if status is not False:
        ledger.record_outcome("https://a.com", status, reason, path)


@pytest.mark.parametrize("status,reason,refused", [
    ("CONFIRMED", "2 signals", True),
    ("SUBMITTED_UNCONFIRMED", "only 1 signal", True),
    (False, "", True),                                   # crash: no outcome recorded
    ("FAILED_SUBMIT", "CLICK_ERROR: TimeoutError", True),
    ("BLOCKED", "VERIFY: HTTP_403", False),
    ("BLOCKED", "VERIFY: RECAPTCHA", False),
    ("FAILED_SUBMIT", "VALIDATION_ERRORS: Email is required", False),
])
def test_ledger_refuses_only_when_a_lead_may_exist(tmp_path, status, reason, refused):
    path = tmp_path / "s.json"
    _attempt(path, status, reason)
    if refused:
        with pytest.raises(ledger.ResubmitRefused) as e:
            ledger.check("https://www.a.com/x", path)
        assert "--allow-resubmit" in str(e.value) and "may have created" in str(e.value)
        ledger.check("https://a.com", path, allow_resubmit=True)  # override still works
    else:
        ledger.check("https://a.com", path)  # automatic retry allowed


def test_one_risky_attempt_among_safe_ones_still_refuses(tmp_path):
    path = tmp_path / "s.json"
    _attempt(path, "BLOCKED", "VERIFY: HTTP_403")
    ledger.record_attempt("https://a.com", "runs/b", path)  # allowed: the only prior attempt was lead-free
    ledger.record_outcome("https://a.com", "SUBMITTED_UNCONFIRMED", "no signal", path)
    with pytest.raises(ledger.ResubmitRefused):
        ledger.check("https://a.com", path)
