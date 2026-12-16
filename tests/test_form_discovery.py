"""Fixture tests for form discovery: stem triggers, never-click list, price-block fallback,
popup-vs-vehicle-form preference, delayed popups, click-retry past a chat teaser. Local HTML only."""
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot.form import MAX_TRIGGER_TRIES, find_form

LOG = logging.getLogger("t")


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1100, "height": 750})
        yield pg
        b.close()


MODAL = """<div id="m" style="display:none;position:fixed;inset:60px;background:#fff;z-index:50"><form>
 <input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">
 <button type="submit">Send</button></form></div>"""
OPEN = "onclick=\"document.getElementById('m').style.display='block'\""
VEHICLE = "<h1>2026 Chevrolet Trax Activ</h1><p>$24,990</p>"
PROMO = """<div id="promo" style="position:fixed;right:20px;top:20px;width:300px;height:260px;background:#fee;z-index:30">
 <form><input name="first_name"><input name="last_name"><input name="email"><input name="phone"><button>SUBMIT</button></form></div>"""
INLINE = """<form id="own" style="margin-top:20px"><input name="firstName"><input name="lastName"><input type="email" name="email">
 <input type="tel" name="phone"><button type="submit">Check Availability</button></form>"""


# ---- stem tier (VOCABULARY fix: replaces adding "today's price" as an individual phrase) ----
@pytest.mark.parametrize("label", ["Get Today's Price", "See Our Offer", "Request a Quote", "Am I Eligible? Check Availability"])
def test_stem_tier_matches_lead_intent_words(page, label):
    page.set_content(f"{VEHICLE}<button {OPEN}>{label}</button>{MODAL}")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"] and found["form"]["trigger"] == label


def test_stem_tier_ignores_header_and_nav_menu_buttons(page):
    page.set_content(f"""<header><button {OPEN}>Special Offers</button></header>{VEHICLE}{MODAL}
      <nav><button aria-expanded="false" {OPEN}>Price Range</button></nav>""")
    assert find_form(page, LOG, late_wait_s=0)["tries"] == []


# ---- never-click list (STRUCTURAL + VOCABULARY) ----
@pytest.mark.parametrize("label", ["Track Price", "Open My Cars", "Sign In", "Save to Favorites", "Price Alert", "New", "Compare"])
def test_never_clicked_even_if_it_would_open_a_form(page, label):
    page.set_content(f"{VEHICLE}<button {OPEN}>{label}</button>{MODAL}")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"] is None and found["tries"] == []


def test_fallback_only_near_price_block_and_max_three(page):
    far = "<div style='height:3000px'></div>"
    btns = "".join(f"<button>Ask Something {i}</button>" for i in range(6))
    page.set_content(f"{VEHICLE}{btns}{far}<button {OPEN}>Talk to a Specialist</button>{MODAL}")
    found = find_form(page, LOG, late_wait_s=0)
    assert len(found["tries"]) <= 3 and all(t["kind"] == "fallback-button" for t in found["tries"])
    assert "Talk to a Specialist" not in [t["text"] for t in found["tries"]]  # far from the price block


def test_fallback_skips_menu_tab_and_dropdown_controls(page):
    page.set_content(f"""{VEHICLE}<button aria-haspopup="menu" {OPEN}>Talk to Sales</button>
      <button role="tab" {OPEN}>Specialist Chat</button><button aria-expanded="false" {OPEN}>Ask Specialist</button>{MODAL}""")
    assert find_form(page, LOG, late_wait_s=0)["tries"] == []


# ---- popup vs vehicle form ----
def test_inline_vehicle_form_preferred_over_preexisting_promo_popup(page):
    page.set_content(f"{VEHICLE}{INLINE}{PROMO}")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"]["origin"] == "preexisting-inline" and found["preexisting_popup_forms"] == 1
    assert found["form"]["group"]["id"] == "own" and found["tries"] == []


def test_trigger_form_beats_promo_popup(page):
    page.set_content(f"{VEHICLE}{PROMO}<button {OPEN}>Check Availability</button>{MODAL}")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"]["origin"] == "trigger" and found["form"]["trigger"] == "Check Availability"
    assert found["preexisting_popup_forms"] == 1


def test_promo_popup_used_when_vehicle_page_has_no_other_form_and_nothing_clicked(page):
    page.set_content(f"{VEHICLE}{PROMO}<button onclick=\"document.title='clicked'\">Track Price</button>")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"]["origin"] == "preexisting-popup" and found["tries"] == [] and page.title() != "clicked"


def test_popup_used_after_known_triggers_fail(page):
    page.set_content(f"{VEHICLE}{PROMO}<button>Request Info</button>")  # trigger does nothing
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"]["origin"] == "preexisting-popup" and len(found["tries"]) == 1


# ---- delayed (timer-driven) popup: the Southwest Kia failure ----
def test_timer_driven_popup_is_found_by_delayed_poll(page):
    page.set_content(f"""{VEHICLE}<script>setTimeout(() => {{ document.body.insertAdjacentHTML('beforeend', `{PROMO}`); }}, 1500);</script>""")
    assert find_form(page, LOG, late_wait_s=0)["form"] is None            # without the poll it is missed
    page.set_content(f"""{VEHICLE}<script>setTimeout(() => {{ document.body.insertAdjacentHTML('beforeend', `{PROMO}`); }}, 1500);</script>""")
    found = find_form(page, LOG, late_wait_s=5)
    assert found["form"] and found["form"]["origin"] == "delayed-appearance"


def test_rescan_after_a_click_that_errors(page):
    # The button animates forever, so Playwright's click times out ("element not stable"). A popup
    # appears on a timer meanwhile. The scan must still run after the errored click and find it.
    page.set_content(f"""{VEHICLE}<style>@keyframes mv {{ from {{ transform: translateX(0) }} to {{ transform: translateX(40px) }} }}
      #b {{ animation: mv .2s infinite alternate }}</style>
      <button id="b">Get Today's Price</button>
      <script>setTimeout(() => document.getElementById('m').style.display = 'block', 600);</script>{MODAL}""")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["tries"][0].get("click_error"), "fixture must make the click error"
    assert found["form"] and found["form"]["origin"] == "trigger"


# ---- the Sleepy Hollow case: a chat teaser sits on top of the trigger ----
def test_trigger_under_chat_teaser_is_clickable_after_widget_dismissed(page):
    page.set_content(f"""{VEHICLE}<button id="b" style="position:fixed;right:60px;bottom:30px;width:200px;height:40px" {OPEN}>Get Today's Price</button>
      <div id="chat" style="position:fixed;right:20px;bottom:20px;width:200px;height:70px;background:#09f;z-index:9">Talk to a human</div>{MODAL}""")
    found = find_form(page, LOG, late_wait_s=0)
    assert found["form"] and found["form"]["trigger"] == "Get Today's Price"


def test_bounded_tries_still_hold_with_stem_tier(page):
    page.set_content(VEHICLE + "".join(f"<button>Get Price {i}</button>" for i in range(9)))
    assert len(find_form(page, LOG, late_wait_s=0)["tries"]) <= MAX_TRIGGER_TRIES
