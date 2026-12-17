import json
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot.dealer import detect_platform, single_platform, zip_from_jsonld, zip_from_text
from leadbot.form import clean_heading
from leadbot.form import classify_field, fill_form, form_mode, scan_frames
from leadbot.vehicle import MIN_SCORE, score_vehicle_link

LOG = logging.getLogger("t")


def test_zip_jsonld():
    ld = json.dumps({"@type": "AutoDealer", "address": {"@type": "PostalAddress", "postalCode": "55344-1234"}})
    assert zip_from_jsonld(["{bad json", ld]) == "55344"
    assert zip_from_jsonld([json.dumps({"@graph": [{"address": {"streetAddress": "1 Main", "postalCode": "60018"}}]})]) == "60018"
    assert zip_from_jsonld([json.dumps({"postalCode": "abc"})]) is None


def test_zip_text():
    assert zip_from_text("12790 Plaza Dr, Eden Prairie, MN 55344 | Sales 952-234-6495") == "55344"
    assert zip_from_text("Call 847-654-3210 or 60018") is None  # no state => no match
    assert zip_from_text("Des Plaines, IL. 60018-2345") == "60018"


@pytest.mark.parametrize("f,role", [
    ({"autocomplete": "given-name"}, "first_name"),
    ({"name": "firstName"}, "first_name"),
    ({"placeholder": "Last Name*"}, "last_name"),
    ({"type": "email"}, "email"),
    ({"name": "contact_email_addr"}, "email"),
    ({"type": "tel"}, "phone"),
    ({"label": "Mobile Phone"}, "phone"),
    ({"id": "postalCode"}, "zip"),
    ({"name": "name"}, "full_name"),
    ({"tag": "textarea"}, "message"),
    ({"tag": "textarea", "name": "comments"}, "message"),
    ({"tag": "select"}, "select"),
    ({"type": "checkbox"}, "checkbox"),
    ({"name": "company"}, "unknown"),
])
def test_classify_field(f, role):
    assert classify_field({"tag": "input", "type": "text", **f}) == role


def test_platform():
    assert detect_platform("<script src='//cdn.dealeron.com/x.js'>") == ["DealerOn"]
    assert detect_platform("<html>") == ["unknown"]


@pytest.mark.parametrize("href,text,ok", [
    ("https://x.com/new/Ford/2025-Ford-F150-1FTFW1E50PFA12345", "2025 Ford F-150", True),
    ("https://x.com/VehicleDetails/new-2026-Chevrolet-Trax-1RS-Chaska-MN/5873210", "", True),
    ("https://x.com/inventory/new/nissan/sentra/3N1AB8CV5TY123456", "", True),
    ("https://x.com/new-inventory/index.htm", "New", False),
    ("https://x.com/searchnew.aspx?Year=2026&Make=Chevrolet", "", False),
    ("https://x.com/inventory/new/nissan/rogue?years=2027&paymenttype=cash", "Rogue", False),
    ("https://x.com/compare/1FTFW1E50PFA12345", "Compare", False),
    ("https://x.com/finance/new-2026-ford", "Finance", False),
])
def test_vehicle_scoring(href, text, ok):
    assert (score_vehicle_link(href, text, "body", "https://x.com/new-inventory/index.htm")[0] >= MIN_SCORE) is ok


def test_vehicle_nav_links_excluded():
    assert score_vehicle_link("https://x.com/new/2025-ford-f150-1FTFW1E50PFA12345", "F-150", "nav")[0] == 0


FORM_HTML = """<form id="lead">
 <input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">
 <input name="zip" required><textarea name="comments" required></textarea>
 <input name="website" style="position:absolute;left:-9999px">
 <input name="company_hp" style="display:none"><input name="nickname" class="hp-field">
 <select name="x"><option>a</option></select>
 <button type="submit">Check Availability</button></form>"""


def test_fill_skips_honeypots_and_reads_back():
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 800, "height": 600})
        pg.set_content(FORM_HTML)
        forms = scan_frames(pg)
        assert len(forms) == 1 and form_mode(forms[0], pg) == "inline"
        res = fill_form(pg, forms[0], "60018", LOG)
        vals = {x["role"]: x for x in res["filled"]}
        assert vals["phone"]["readback"] == "847-654-3210" and vals["zip"]["value"] == "60018"
        assert vals["message"]["value"] == "Test inquiry - please disregard."
        assert pg.input_value("[name=website]") == "" and pg.input_value("[name=company_hp]") == ""
        assert pg.input_value("[name=nickname]") == ""
        assert not res["required_skipped"] and all(x["ok"] for x in res["filled"])
        b.close()


def test_platform_is_one_value_only_when_exactly_one_fingerprint_matches():
    assert single_platform(["DealerOn"]) == "DealerOn"
    assert single_platform(["DealerOn", "Dealer Inspire", "Dealer.com"]) == "unknown"     # ambiguous: not a platform
    assert single_platform([]) == "unknown" and single_platform(["unknown"]) == "unknown"


def test_form_heading_loses_a_trailing_close_label():
    assert clean_heading("Unlock Price close") == "Unlock Price"
    assert clean_heading("Get a Quote \u00d7") == "Get a Quote" and clean_heading("Contact us x") == "Contact us"
    assert clean_heading("Close the deal") == "Close the deal" and clean_heading("Check Availability") == "Check Availability" and clean_heading("") == ""
