"""Navigation: click-through keeps Referer; fallback to goto (with Referer) when no visible link.
Browser selection order. All local: pages are served through page.route on a fake host."""
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot.browser import channel_order, navigate_ex

LOG = logging.getLogger("t")
HOME = "http://dealer.test/"
INV = "http://dealer.test/new-inventory/"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def make_page(browser, home_html):
    seen: list[dict] = []
    ctx = browser.new_context()
    pg = ctx.new_page()

    def handler(route):
        req = route.request
        seen.append({"url": req.url, "referer": req.headers.get("referer"), "dest": req.headers.get("sec-fetch-site")})
        body = home_html if req.url == HOME else "<html><title>Inventory</title><h1>New</h1></html>"
        route.fulfill(status=200, content_type="text/html", body=body)

    pg.route("http://dealer.test/**", handler)
    pg.goto(HOME)
    return pg, seen


def test_click_navigation_sends_referer(browser):
    pg, seen = make_page(browser, f'<a href="{INV}">New Inventory</a>')
    resp, how = navigate_ex(pg, INV, LOG, via_click=True)
    assert how == "click" and resp.status == 200
    assert seen[-1]["url"] == INV and seen[-1]["referer"] == HOME


def test_target_blank_link_still_navigates_in_same_tab(browser):
    pg, seen = make_page(browser, f'<a target="_blank" href="{INV}">New Inventory</a>')
    resp, how = navigate_ex(pg, INV, LOG, via_click=True)
    assert how == "click" and pg.url == INV and len(pg.context.pages) == 1


def test_hidden_link_falls_back_to_goto_but_keeps_referer(browser):
    pg, seen = make_page(browser, f'<div style="display:none"><a href="{INV}">New</a></div>')
    resp, how = navigate_ex(pg, INV, LOG, via_click=True)
    assert how == "goto" and resp.status == 200 and seen[-1]["referer"] == HOME


def test_no_link_on_page_falls_back_to_goto(browser):
    pg, seen = make_page(browser, "<p>no links</p>")
    _, how = navigate_ex(pg, INV, LOG, via_click=True)
    assert how == "goto" and pg.url == INV


def test_link_with_hash_and_trailing_slash_difference_still_matches(browser):
    pg, _ = make_page(browser, '<a href="/new-inventory/#top">New Inventory</a>')
    _, how = navigate_ex(pg, "http://dealer.test/new-inventory", LOG, via_click=True)
    assert how == "click"


def test_default_navigation_is_still_plain_goto(browser):
    pg, seen = make_page(browser, f'<a href="{INV}">New</a>')
    _, how = navigate_ex(pg, INV, LOG)
    assert how == "goto"


# ---- browser selection ----
def test_default_channel_order_is_chrome_edge_bundled():
    assert channel_order(None) == ["chrome", "msedge", None]


def test_explicit_channel_has_no_silent_fallback():
    assert channel_order("chrome") == ["chrome"]
    assert channel_order("chromium") == [None] and channel_order("bundled") == [None]


# ---- collapsed-menu navigation (STRUCTURAL) ----
from leadbot.inventory import find_inventory, pick_child_score  # noqa: E402

PARENT = "http://dealer.test/search/new-make/?tp=new"
CHILD = "http://dealer.test/new-inventory/"
MENU_CSS = "<style>ul.sub{display:none} ul.sub.open{display:block} .dd:hover ul.hov{display:block} ul.hov{display:none}</style>"


def routed(browser, home_html, extra=None):
    seen: list[str] = []
    pg = browser.new_context().new_page()

    def handler(route):
        seen.append(route.request.url)
        body = home_html if route.request.url == HOME else "<html><title>Page</title><h1>%s</h1></html>" % route.request.url
        route.fulfill(status=200, content_type="text/html", body=body)

    pg.route("http://dealer.test/**", handler)
    pg.goto(HOME)
    return pg, seen


TOGGLE_PARENT = f"""{MENU_CSS}<nav><ul><li class="dd"><a class="parent" href="{PARENT}" onclick="event.preventDefault();this.nextElementSibling.classList.toggle('open')">New Vehicles &#9660;</a>
  <ul class="sub"><li><a href="{CHILD}">All New Vehicles</a></li><li><a href="http://dealer.test/used-cars/">Pre-Owned</a></li></ul></li></ul></nav>"""


def test_parent_link_that_only_toggles_a_menu_then_revealed_child_is_clicked(browser):
    pg, seen = routed(browser, TOGGLE_PARENT)
    resp, how = navigate_ex(pg, PARENT, LOG, via_click=True, pick_child=pick_child_score)
    assert how == "click-menu-child" and pg.url == CHILD
    assert PARENT not in seen  # the parent URL itself was never requested (the click only toggled)


def test_toggle_parent_without_a_picker_falls_back_to_goto(browser):
    pg, seen = routed(browser, TOGGLE_PARENT)
    _, how = navigate_ex(pg, PARENT, LOG, via_click=True)
    assert how == "goto" and pg.url == PARENT


def test_child_that_scores_badly_is_not_clicked(browser):
    html = TOGGLE_PARENT.replace("All New Vehicles", "Pre-Owned Specials").replace(CHILD, "http://dealer.test/used-cars/specials/")
    pg, seen = routed(browser, html)
    _, how = navigate_ex(pg, PARENT, LOG, via_click=True, pick_child=pick_child_score)
    assert how == "goto"  # nothing usable was revealed (used/pre-owned links are excluded)


def test_hover_only_menu_hidden_child_is_revealed_and_clicked(browser):
    html = f"""{MENU_CSS}<ul><li class="dd"><a href="#">Inventory</a><ul class="hov"><li><a href="{CHILD}">New Inventory</a></li></ul></li></ul>"""
    pg, seen = routed(browser, html)
    _, how = navigate_ex(pg, CHILD, LOG, via_click=True)
    assert how == "click-menu" and pg.url == CHILD


def test_click_toggle_button_menu_hidden_child_is_revealed_and_clicked(browser):
    html = f"""{MENU_CSS}<div><div><button aria-expanded="false" onclick="this.nextElementSibling.classList.add('open')">Shop</button>
      <ul class="sub"><li><a href="{CHILD}">New Inventory</a></li></ul></div></div>"""
    pg, seen = routed(browser, html)
    _, how = navigate_ex(pg, CHILD, LOG, via_click=True)
    assert how == "click-menu" and pg.url == CHILD


def test_a_toggle_that_is_a_real_link_and_navigates_is_undone(browser):
    # hidden child; the only toggle is an <a> that really navigates and opens nothing: we go back, then use goto
    html = f"""{MENU_CSS}<ul><li><a href="http://dealer.test/about/">About Us</a><ul class="sub"><li><a href="{CHILD}">New Inventory</a></li></ul></li></ul>"""
    pg, seen = routed(browser, html)
    _, how = navigate_ex(pg, CHILD, LOG, via_click=True)
    assert how == "goto" and pg.url == CHILD
    assert seen.index("http://dealer.test/about/") < seen.index(CHILD)  # it was visited, then abandoned


class StubEv:
    log = LOG

    def screenshot(self, page, name):
        return None


def test_find_inventory_on_a_dropdown_only_homepage(browser):
    pg, seen = routed(browser, TOGGLE_PARENT)
    res = find_inventory(pg, HOME, StubEv())
    assert res.ok and res.detail["url"] == CHILD
    first = res.detail["attempts"][0]
    assert first["nav"] in ("click-menu", "click-menu-child") and first["landed"] == CHILD
