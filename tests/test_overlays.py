"""Fixture tests for the generic overlay handler (local HTML only, no network)."""
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot.overlays import ensure_clickable

LOG = logging.getLogger("t")

PAGE = """<html><body style="margin:0">
<button id="target" style="position:absolute;left:100px;top:100px;width:120px;height:40px">Go</button>
%s
<script>document.getElementById('target').onclick = () => document.title = 'clicked';</script>
</body></html>"""

ROLE_DIALOG = """<div role="dialog" aria-modal="true" style="position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:10">
  <div style="background:#fff;margin:50px"><p>Join our list!</p>
  <button aria-label="Close" onclick="this.closest('[role=dialog]').remove()">x</button></div></div>"""

# Not a dialog role: a plain fixed popup with a close button (like a "sign in" flyout).
PLAIN_POPUP = """<div id="pop" style="position:fixed;left:0;top:0;width:400px;height:300px;background:#eee;z-index:10">
  Sign in for the best experience <button onclick="document.getElementById('pop').remove()">Close</button></div>"""

ESC_DIALOG = """<div role="dialog" style="position:fixed;inset:0;background:#fff;z-index:10">Esc me</div>
<script>addEventListener('keydown', e => { if (e.key === 'Escape') document.querySelector('[role=dialog]').remove(); });</script>"""

# Undismissable cover: must be reported as not clickable (never claim it is).
STUCK = """<div style="position:fixed;inset:0;background:#fff;z-index:10">no way out</div>"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def run(browser, html):
    pg = browser.new_page(viewport={"width": 800, "height": 600})
    pg.set_content(PAGE % html)
    ok = ensure_clickable(pg, pg.locator("#target"), LOG)
    if ok:
        pg.locator("#target").click(timeout=2000)
    return ok, pg.title()


def test_no_overlay(browser):
    assert run(browser, "") == (True, "clicked")


def test_dialog_close_button(browser):
    assert run(browser, ROLE_DIALOG) == (True, "clicked")


def test_plain_popup_covering_target(browser):
    assert run(browser, PLAIN_POPUP) == (True, "clicked")


def test_escape_closes_dialog(browser):
    assert run(browser, ESC_DIALOG) == (True, "clicked")


def test_stuck_overlay_reports_false(browser):
    ok, title = run(browser, STUCK)
    assert ok is False and title != "clicked"


def test_user_agent_has_no_headless_token():
    from leadbot.browser import normal_user_agent
    ua = normal_user_agent("160.0.8195.19")
    assert "HeadlessChrome" not in ua and "Chrome/160.0.8195.19" in ua


# --- target INSIDE a modal (e.g. the lead-form modal): the modal must survive ---
FORM_MODAL = """<div id="lead" role="dialog" aria-modal="true" style="position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:10">
  <div style="background:#fff;margin:50px;padding:20px">
    <button aria-label="Close" onclick="document.getElementById('lead').remove()">x</button>
    <input id="email" type="email" style="width:200px;height:30px">
  </div></div>
<script>addEventListener('keydown', e => { if (e.key === 'Escape') { const m = document.getElementById('lead'); if (m) m.remove(); } });</script>"""

# Lead modal plus an unrelated popup stacked on top of it: only the popup may be dismissed.
FORM_MODAL_PLUS_POPUP = FORM_MODAL + """
<div id="promo" role="dialog" style="position:fixed;left:0;top:0;width:100%;height:100%;background:#fff;z-index:20">
  Promo! <button onclick="document.getElementById('promo').remove()">Close</button></div>"""


def fill_in_modal(browser, html):
    pg = browser.new_page(viewport={"width": 800, "height": 600})
    pg.set_content("<html><body>" + html + "</body></html>")
    field = pg.locator("#email")
    ok = ensure_clickable(pg, field, LOG)
    if ok:
        field.fill("test@gmail.com", timeout=2000)
    return pg, ok


def test_target_inside_modal_keeps_modal_open_and_fillable(browser):
    pg, ok = fill_in_modal(browser, FORM_MODAL)
    assert ok is True
    assert pg.locator("#lead").count() == 1, "modal containing the target was closed"
    assert pg.locator("#email").input_value() == "test@gmail.com"


def test_unrelated_popup_over_form_modal_is_closed_but_modal_stays(browser):
    pg, ok = fill_in_modal(browser, FORM_MODAL_PLUS_POPUP)
    assert ok is True
    assert pg.locator("#promo").count() == 0
    assert pg.locator("#lead").count() == 1
    assert pg.locator("#email").input_value() == "test@gmail.com"


# Plain-div fixed modal: NO role/aria/dialog attributes. Escape handler + close button would kill it.
PLAIN_FIXED_MODAL = """<div id="lead" style="position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:5">
  <div style="background:#fff;margin:50px;padding:20px">
    <button onclick="document.getElementById('lead').remove()">Close</button>
    <input id="email" type="email" style="width:200px;height:30px">
  </div></div>
<script>addEventListener('keydown', e => { if (e.key === 'Escape') { const m = document.getElementById('lead'); if (m) m.remove(); } });</script>"""

HIGH_Z_MODAL = PLAIN_FIXED_MODAL.replace("position:fixed;inset:0;", "position:absolute;left:0;top:0;width:100%;height:100%;").replace("z-index:5", "z-index:999")


def test_plain_div_fixed_modal_stays_open_and_fillable(browser):
    pg, ok = fill_in_modal(browser, PLAIN_FIXED_MODAL)
    assert ok is True
    assert pg.locator("#lead").count() == 1, "plain-div modal was closed by Escape/close"
    assert pg.locator("#email").input_value() == "test@gmail.com"


def test_high_zindex_absolute_modal_stays_open_and_fillable(browser):
    pg, ok = fill_in_modal(browser, HIGH_Z_MODAL)
    assert ok is True
    assert pg.locator("#lead").count() == 1
    assert pg.locator("#email").input_value() == "test@gmail.com"


# ---- floating widgets (chat teasers) and multi-point coverage ----
# STRUCTURAL fixes: sample several points across the target; dismiss small fixed corner widgets.
TEASER_CLOSE = """<div id="chat" style="position:fixed;right:20px;bottom:20px;width:180px;height:70px;background:#09f;z-index:5">
  Talk to a human <button aria-label="Close" onclick="document.getElementById('chat').remove()">x</button></div>"""
TEASER_NO_CLOSE = """<div id="chat" style="position:fixed;right:20px;bottom:20px;width:180px;height:70px;background:#09f;z-index:5">Talk to a human</div>"""
# Target sits at bottom-right; the teaser overlaps ONLY its right edge (centre is clear).
EDGE_PAGE = """<html><body style="margin:0;height:3000px">
<button id="target" style="position:fixed;right:150px;bottom:30px;width:200px;height:40px">Get Today's Price</button>
%s<script>document.getElementById('target').onclick = () => document.title = 'clicked';</script></body></html>"""
# Target placed so the teaser covers its CENTRE.
CENTRE_PAGE = """<html><body style="margin:0;height:3000px">
<button id="target" style="position:fixed;right:60px;bottom:30px;width:200px;height:40px">Get Today's Price</button>
%s<script>document.getElementById('target').onclick = () => document.title = 'clicked';</script></body></html>"""


def run_page(browser, html):
    pg = browser.new_page(viewport={"width": 1000, "height": 700})
    pg.set_content(html)
    ok = ensure_clickable(pg, pg.locator("#target"), LOG)
    if ok:
        pg.locator("#target").click(timeout=2000)
    return ok, pg.title(), pg.locator("#chat").count()


def test_teaser_over_centre_is_dismissed_via_its_close_control(browser):
    assert run_page(browser, CENTRE_PAGE % TEASER_CLOSE) == (True, "clicked", 0)


def test_teaser_without_close_control_is_hidden_and_target_clicks(browser):
    ok, title, _ = run_page(browser, CENTRE_PAGE % TEASER_NO_CLOSE)
    assert (ok, title) == (True, "clicked")


def test_teaser_over_edge_only_is_still_dismissed(browser):
    # Playwright's centre click would work here; sampling several points still finds and clears the widget.
    assert run_page(browser, EDGE_PAGE % TEASER_CLOSE) == (True, "clicked", 0)


def test_target_is_scrolled_to_viewport_centre(browser):
    pg = browser.new_page(viewport={"width": 800, "height": 600})
    pg.set_content('<body style="margin:0"><div style="height:2500px"></div><button id="target">Go</button><div style="height:2500px"></div></body>')
    assert ensure_clickable(pg, pg.locator("#target"), LOG)
    y = pg.locator("#target").bounding_box()["y"]
    assert 200 < y < 400


def test_large_fixed_container_of_target_is_not_a_widget(browser):
    # A small fixed modal that CONTAINS the target must never be hidden as if it were a chat teaser.
    html = """<html><body><div id="m" style="position:fixed;left:10px;bottom:10px;width:260px;height:120px;background:#eee;z-index:20">
      <button id="target" style="width:100px;height:30px">Go</button></div>
      <script>document.getElementById('target').onclick = () => document.title = 'clicked';</script></body></html>"""
    pg = browser.new_page(viewport={"width": 1000, "height": 700})
    pg.set_content(html)
    assert ensure_clickable(pg, pg.locator("#target"), LOG)
    assert pg.locator("#m").is_visible()


def test_target_the_page_cannot_scroll_into_view_is_not_reported_covered(browser):
    # Regression (courtesychev): scroll-locked page, target below the viewport. The centre point is
    # off-screen, so there are no in-viewport samples; this used to throw and report "not clickable".
    pg = browser.new_page(viewport={"width": 800, "height": 500})
    # body{position:fixed} is the usual scroll-lock: scrollIntoView cannot move it.
    pg.set_content('<body style="margin:0;position:fixed;width:100%"><div style="height:900px"></div>'
                   '<button id="target">Check Availability</button></body>')
    assert pg.locator("#target").bounding_box()["y"] > 500  # really below the viewport
    assert ensure_clickable(pg, pg.locator("#target"), LOG) is True


# ---- widget exclusions and logging (STRUCTURAL) ----
def test_hidden_widget_is_logged_for_result_json(browser):
    from leadbot import overlays
    overlays.WIDGET_ACTIONS.clear()
    run_page(browser, CENTRE_PAGE % TEASER_NO_CLOSE)
    assert [a["action"] for a in overlays.WIDGET_ACTIONS] == ["hidden"]
    assert overlays.WIDGET_ACTIONS[0]["element"].startswith("DIV")


def test_small_corner_lead_form_is_never_hidden_as_a_widget(browser):
    lead = """<div id="chat" style="position:fixed;right:20px;bottom:20px;width:180px;height:70px;background:#09f;z-index:5">
      <form><input name="email"></form></div>"""
    pg = browser.new_page(viewport={"width": 1000, "height": 700})
    pg.set_content(CENTRE_PAGE % lead)
    from leadbot import overlays
    overlays.WIDGET_ACTIONS.clear()
    ensure_clickable(pg, pg.locator("#target"), LOG)
    assert pg.locator("#chat").is_visible() and not [a for a in overlays.WIDGET_ACTIONS if a["action"] == "hidden"]


def test_small_corner_consent_banner_is_never_hidden_as_a_widget(browser):
    banner = """<div id="chat" class="cookie-consent" style="position:fixed;right:20px;bottom:20px;width:180px;height:70px;background:#ccc;z-index:5">We use cookies</div>"""
    pg = browser.new_page(viewport={"width": 1000, "height": 700})
    pg.set_content(CENTRE_PAGE % banner)
    from leadbot import overlays
    overlays.WIDGET_ACTIONS.clear()
    ensure_clickable(pg, pg.locator("#target"), LOG)
    assert pg.locator("#chat").is_visible() and not [a for a in overlays.WIDGET_ACTIONS if a["action"] == "hidden"]


def test_full_width_fixed_header_is_not_a_widget(browser):
    # Regression (found live): a thin full-width fixed bar has a small AREA but is not a corner element.
    header = """<div id="chat" style="position:fixed;left:0;top:0;width:100%;height:60px;background:#222;color:#fff;z-index:9">Site header</div>"""
    page_html = """<html><body style="margin:0;height:3000px"><button id="target" style="position:fixed;left:100px;top:20px;width:200px;height:90px">Go</button>%s</body></html>""" % header
    pg = browser.new_page(viewport={"width": 1000, "height": 700})
    pg.set_content(page_html)
    from leadbot import overlays
    overlays.WIDGET_ACTIONS.clear()
    ensure_clickable(pg, pg.locator("#target"), LOG)
    assert pg.locator("#chat").is_visible() and not [a for a in overlays.WIDGET_ACTIONS if a["action"] == "hidden"]


# ---------------- regression: a dialog that contains the target is never closed ----------------
def test_overlay_step_never_closes_a_dialog_containing_the_target(browser):
    """The rule behind the Legacy Toyota check: clear_overlays may close OTHER dialogs, never the one holding the target."""
    from leadbot.overlays import clear_overlays
    html = """<html><body>
      <div id="lightbox" role="dialog" style="position:fixed;left:0;top:0;width:200px;height:60px;z-index:5">1/23 <button aria-label="Close" onclick="this.parentElement.remove()">x</button></div>
      <div id="formmodal" role="dialog" aria-modal="true" style="position:fixed;inset:80px;background:#fff;z-index:20">
        <button aria-label="Close" id="x" onclick="this.parentElement.remove()">x</button><input id="t" name="email"></div></body></html>"""
    pg = browser.new_page()
    pg.set_content(html)
    clicked = clear_overlays(pg, LOG, keep=pg.query_selector("#t"))
    assert pg.query_selector("#formmodal") is not None and pg.query_selector("#t").is_visible()   # the target's dialog stays
    assert clicked == ["Close"] and pg.query_selector("#lightbox") is None                           # the unrelated one is the only one closed
    pg.close()
