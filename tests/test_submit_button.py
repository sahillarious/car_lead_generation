"""Submit-button discovery beyond the form element: modal footers, form="id" linkage, other dialogs never searched.
Fixture pages are served through context.route; nothing touches the network."""
import html
import json
from contextlib import contextmanager
from urllib.parse import urlparse

import pytest
from playwright.sync_api import sync_playwright

from leadbot import pipeline
from test_live import HOME_HTML, INV_HTML, VIN

HOME = "http://dealer.test/"
FIELDS = """<input style="display:block;height:30px" name="firstName"><input style="display:block;height:30px" name="lastName">
<input style="display:block;height:30px" type="email" name="email"><input style="display:block;height:30px" type="tel" name="phone">"""
SEND = """fetch('/api/lead', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(Object.fromEntries(new FormData(document.getElementById('f'))))})
  .then(() => { document.getElementById('msg').textContent = "Thank you! We'll be in touch shortly."; document.getElementById('f').style.display = 'none'; });"""
WRONG = """<div role="dialog" id="other" style="position:fixed;right:10px;top:10px;width:260px;height:90px;background:#eee;z-index:60">
  <p>Newsletter</p><button type="submit" onclick="fetch('/log?c=wrong')">Request Info</button><button onclick="fetch('/log?c=cancel')">Cancel</button></div>"""


SEND_ATTR = html.escape(SEND, quote=True)


def vdp(variant):
    opener = '<button id="open" onclick="document.getElementById(\'m\').style.display=\'block\'">Check Availability</button>'
    head = f'<html><title>2026 Chevrolet Trax</title><body><h1>2026 Chevrolet Trax Activ</h1><p>$24,990</p><p>VIN {VIN}</p>{opener}'
    msg = '<div id="msg"></div>'
    if variant in ("footer", "footer_plus_other_dialog"):
        # fields in a <form> whose only submit is HIDDEN (like the real site); the visible submit lives in the modal FOOTER, outside the form
        body = (f'<div id="m" style="display:none;position:fixed;inset:40px;background:#fff;z-index:50"><div class="content"><form id="f">'
                f'<h3>Check Availability for 2026 Chevrolet Trax</h3>{FIELDS}<input type="submit" id="hidden-submit" style="display:none" value="Check Availability"></form>{msg}</div>'
                f'<div class="footer"><button type="button" onclick="{SEND_ATTR}">Check Availability</button><button type="button" aria-label="Close" onclick="document.getElementById(\'m\').style.display=\'none\'">Close</button></div></div>')
        return head + body + (WRONG if variant == "footer_plus_other_dialog" else "") + "</body></html>"
    if variant == "form_attr":
        # inline form with no button inside it; the submit sits elsewhere on the page, linked by form="f"
        body = (f'<form id="f"><h3>Check Availability for 2026 Chevrolet Trax</h3>{FIELDS}</form>{msg}'
                f'<div style="margin-top:200px"><button type="submit" form="f" onclick="{SEND_ATTR}">Send Request</button></div>')
        return head.replace(opener, "") + body + "</body></html>"
    raise ValueError(variant)


@pytest.fixture
def site(tmp_path, monkeypatch):
    st = {"variant": "footer", "clicks": [], "posts": 0, "ledger": tmp_path / "submitted.json"}

    def handler(route):
        req, u = route.request, urlparse(route.request.url)
        if req.method == "POST" and u.path == "/api/lead":
            st["posts"] += 1
            return route.fulfill(status=200, content_type="application/json", body='{"success": true}')
        if u.path == "/log":
            st["clicks"].append(u.query.split("=")[1])
            return route.fulfill(status=204, body="")
        page = {"/": HOME_HTML, "/new-inventory/": INV_HTML}.get(u.path)
        if u.path.startswith("/new/"):
            page = vdp(st["variant"])
        route.fulfill(status=200 if page else 404, content_type="text/html", body=page or "nf")

    @contextmanager
    def fake_open_page(headed, channel, info=None):
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            ctx = b.new_context(viewport={"width": 1366, "height": 850})
            ctx.route("http://dealer.test/**", handler)
            ctx.set_default_timeout(15000)
            if info is not None:
                info.update(used="mock-chromium")
            yield ctx.new_page()
            ctx.close()
            b.close()

    monkeypatch.setattr(pipeline.browser, "open_page", fake_open_page)
    st["run"] = lambda: pipeline.run(HOME, True, False, None, tmp_path / "runs", ledger_path=st["ledger"], verify_budget_s=20)
    return st


def test_submit_in_a_modal_footer_outside_the_form_is_found_and_clicked_once(site):
    res, d = site["run"]()
    r = json.loads((d / "result.json").read_text())
    assert res.status == "CONFIRMED" and site["posts"] == 1 and site["clicks"] == []           # never the Close button
    assert r["stages"][-2]["detail"]["button"] == "Check Availability"


def test_a_separate_dialog_with_its_own_buttons_is_never_picked(site):
    site["variant"] = "footer_plus_other_dialog"
    res, d = site["run"]()
    assert res.status == "CONFIRMED" and site["posts"] == 1
    assert "wrong" not in site["clicks"]   # its 'Request Info' submit-type button is never picked (the overlay step may still close that dialog via 'Cancel': a different job)


def test_button_linked_by_form_attribute_is_found(site):
    site["variant"] = "form_attr"
    res, d = site["run"]()
    r = json.loads((d / "result.json").read_text())
    assert res.status == "CONFIRMED" and site["posts"] == 1 and r["stages"][-2]["detail"]["button"] == "Send Request"


def test_no_submit_anywhere_still_reports_no_submit_button(site, monkeypatch):
    site["variant"] = "footer"
    monkeypatch.setattr("leadbot.submit.pick_submit", lambda c: None)
    res, _ = site["run"]()
    assert res.status == "FAILED_SUBMIT" and res.reason == "NO_SUBMIT_BUTTON" and site["posts"] == 0 and not site["ledger"].exists()
