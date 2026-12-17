"""Fixture tests for the Stage 2 decisions (consent guard, block naming, triggers, required fields, multi-step)."""
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot.browser import detect_block, dismiss_consent
from leadbot.form import (MAX_TRIGGER_TRIES, TRIGGERS, advance_if_safe, fill_form, find_form, multi_step_button,
                          scan_frames)

LOG = logging.getLogger("t")


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page(viewport={"width": 900, "height": 700})
    yield pg
    pg.close()


def serve(page, pages: dict[str, str]):
    page.route("http://t.test/**", lambda r: r.fulfill(
        status=200, content_type="text/html", body=pages.get(r.request.url.split("t.test")[1], "<h1>other</h1>")))


# ---- consent ----
def test_consent_never_follows_do_not_sell_link_and_prefers_deny(page):
    serve(page, {"/": """<a href="/privacy">Do Not Sell My Information</a>
        <button id="deny" onclick="document.title='denied'">Deny targeting cookies</button>
        <button onclick="document.title='accepted'">Allow all cookies</button>"""})
    page.goto("http://t.test/")
    assert dismiss_consent(page, LOG) == "Deny targeting cookies"
    assert page.title() == "denied" and page.url == "http://t.test/"


def test_consent_link_to_other_page_is_skipped(page):
    serve(page, {"/": '<a href="/privacy">Close</a>'})
    page.goto("http://t.test/")
    assert dismiss_consent(page, LOG) is None and page.url == "http://t.test/"


def test_consent_click_that_navigates_goes_back(page):
    serve(page, {"/": '<button onclick="location.href=\'/elsewhere\'">Decline</button>', "/elsewhere": "<h1>x</h1>"})
    page.goto("http://t.test/")
    assert dismiss_consent(page, LOG) == "Decline"
    assert page.url == "http://t.test/"


# ---- block naming ----
@pytest.mark.parametrize("html,status,kind", [
    ("<title>Attention Required! | Cloudflare</title><h1>Sorry, you have been blocked</h1>", 403, "CLOUDFLARE"),
    ("<title>Just a moment...</title>", 200, "CLOUDFLARE"),
    ("<title>Access Denied</title>Reference #18.9386c817.1797380677.a54966", 403, "AKAMAI"),
    ("<title>Forbidden</title>nope", 403, "HTTP_403"),
    ("<title>Too many</title>", 429, "HTTP_429"),
    ("<title>Home</title><p>hello</p>", 200, None),
])
def test_detect_block(page, html, status, kind):
    page.set_content(html)
    assert detect_block(page, status) == kind


# ---- triggers ----
def test_contact_us_is_last_trigger():
    import re
    order = [i for i, p in enumerate(TRIGGERS) if re.search(p, "Contact Us", re.I)]
    assert order == [len(TRIGGERS) - 1]
    assert any(re.search(p, "I'm Interested", re.I) for p in TRIGGERS)
    assert any(re.search(p, "Get This Price", re.I) for p in TRIGGERS)
    assert any(re.search(p, "Get My E-Price", re.I) for p in TRIGGERS)


FORM = """<div id="m" style="display:none;position:fixed;inset:20px;background:#fff;z-index:50"><form>
 <input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">
 <button type="submit">Send</button></form></div>"""


def test_contact_us_phone_panel_is_not_accepted_then_next_trigger_works(page):
    page.set_content(f"""
      <button onclick="document.getElementById('p').style.display='block'">Contact Us</button>
      <div id="p" style="display:none">Sales 555-1111 Parts 555-2222</div>
      <button onclick="document.getElementById('m').style.display='block'">I'm Interested</button>{FORM}""")
    found = find_form(page, LOG)
    assert found["form"] and found["form"]["trigger"] == "I'm Interested"
    assert [t["text"] for t in found["tries"]] == ["I'm Interested"]  # known-trigger priority beat Contact Us


def test_contact_us_only_accepted_when_it_yields_email_and_phone(page):
    page.set_content("""<button onclick="document.getElementById('p').style.display='block'">Contact Us</button>
      <div id="p" style="display:none">Sales 555-1111</div>""")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"] is None and found["tries"][0]["text"] == "Contact Us" and not found["tries"][0]["form_found"]


def test_fallback_buttons_when_no_known_trigger(page):
    page.set_content(f"""<h1>2026 Trax Activ</h1><p>$24,990</p>
      <button onclick="document.getElementById('m').style.display='block'">Talk to a Specialist</button>
      <button onclick="document.title='x'">Search inventory</button>{FORM}""")
    found = find_form(page, LOG)
    assert found["form"] and found["tries"][0]["kind"] == "fallback-button"
    assert found["tries"][0]["text"] == "Talk to a Specialist"


def test_trigger_tries_are_bounded(page):
    btns = "".join(f"<button>Ask Question {i}</button>" for i in range(9))
    page.set_content(btns.replace("Ask Question", "Request Info"))
    assert len(find_form(page, LOG, late_wait_s=0)["tries"]) <= MAX_TRIGGER_TRIES


# ---- required checkbox / radio ----
BASE = """<form><input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">%s
 <button type="submit">Send</button></form>"""


def run_fill(page, extra):
    page.set_content(BASE % extra)
    form = scan_frames(page)[0]
    return fill_form(page, form, None, LOG)


def test_required_consent_checkbox_is_ticked_and_recorded(page):
    # was 'reported, never ticked'; since Part B a REQUIRED box with consent wording is ticked (see test_generic_fixes.py)
    res = run_fill(page, '<label><input type="checkbox" name="consent" required> I agree to be contacted *</label>')
    assert res["required_skipped"] == [] and page.locator("[name=consent]").is_checked()
    assert res["consent_ticked"][0]["required_by"][0] == "required-attribute" and res["consent_ticked"][0]["also_mentions"] == ["contacted"]


def test_required_checkbox_without_consent_wording_is_reported_not_ticked(page):
    res = run_fill(page, '<label><input type="checkbox" name="opt" required> Keep me posted *</label>')
    assert [r["reason"] for r in res["required_skipped"]] == ["required-checkbox-not-consent-wording"]
    assert not page.locator("[name=opt]").is_checked()


def test_required_hidden_custom_checkbox_is_still_reported(page):
    res = run_fill(page, '<label>I agree<input type="checkbox" name="consent" required style="opacity:0;position:absolute"></label>')
    assert [r["reason"] for r in res["required_skipped"]] == ["required-checkbox-not-fillable"]


def test_optional_checkbox_is_fine(page):
    assert run_fill(page, '<input type="checkbox" name="news">')["required_skipped"] == []


def test_required_radio_unselected_is_reported(page):
    res = run_fill(page, '<input type="radio" name="how" value="a" required><input type="radio" name="how" value="b">')
    assert [r["reason"] for r in res["required_skipped"]] == ["required-radio-not-fillable"]


def test_required_radio_preselected_by_site_is_ok(page):
    res = run_fill(page, '<input type="radio" name="how" value="a" required checked style="opacity:0;position:absolute">'
                         '<input type="radio" name="how" value="b">')
    assert res["required_skipped"] == []
    assert any(s["reason"].startswith("preselected-by-site") for s in res["skipped"])


# ---- multi-step ----
def test_multi_step_button_detection():
    assert multi_step_button(["Continue"]) == "Continue"
    assert multi_step_button(["Next"]) == "Next"
    assert multi_step_button(["Continue", "Submit"]) is None
    assert multi_step_button(["Check Availability"]) is None


STEP1 = """<div id="s1"><input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">
 <button type="button" onclick="document.getElementById('s1').style.display='none';document.getElementById('s2').style.display='block'">Continue</button></div>
 <div id="s2" style="display:none">%s</div>"""


def two_step(page, step2):
    page.set_content("<form>" + STEP1 % step2 + "</form>")
    form = scan_frames(page)[0]
    fill_form(page, form, None, LOG)
    return advance_if_safe(page, form, "Continue", LOG, live=True)


def test_advance_ok_when_next_step_has_no_new_fields(page):
    r = two_step(page, "<p>Review your details</p><button type='submit'>Submit</button>")
    assert r["ok"] is True


def test_advance_refused_when_next_step_asks_new_fields(page):
    r = two_step(page, "<input name='vehicle_of_interest' placeholder='Vehicle'><button type='submit'>Submit</button>")
    assert r["ok"] is False and r["reason"] == "MULTI_STEP: new-fields" and r["new_fields"]


def test_advance_if_safe_refuses_to_run_in_dry_run(page):
    # Continue/Next can transmit a partial lead: only the live path may call it.
    page.set_content(BASE % "")
    with pytest.raises(RuntimeError, match="live-only"):
        advance_if_safe(page, scan_frames(page)[0], "Continue", LOG)
