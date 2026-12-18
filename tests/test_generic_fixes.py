"""Part B generic fixes: (1) required-consent checkboxes, (2) third-party lead POSTs, (3) inventory index of model groups.
Everything runs against local HTML (set_content / context.route); nothing touches the network."""
import logging

import pytest
from playwright.sync_api import sync_playwright

from leadbot.consent import form_intact
from leadbot.form import fill_form, judge_checkbox, scan_frames
from leadbot.verify import NetCall, Observation, classify_post, evaluate
from leadbot.vehicle import find_vehicle, rank_vehicle_links, sub_listings

LOG = logging.getLogger("t")


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page(viewport={"width": 1000, "height": 900})
    yield pg
    pg.close()


# =============== 1. required-consent checkboxes ===============
def box(**kw):
    f = {"reqHow": [], "errText": "", "label": "", "labelFull": "", "legend": "", "name": "c"}
    f.update(kw)
    return f


@pytest.mark.parametrize("f,decision,wording", [
    (box(reqHow=["required-attribute"], labelFull="I agree to the Terms and Conditions"), "tick", "agree"),
    (box(reqHow=["aria-required"], labelFull="I acknowledge the Privacy Policy"), "tick", "acknowledge"),
    (box(reqHow=["aria-required"], labelFull="I understand", legend="Disclaimer:*"), "tick", "understand"),
    (box(reqHow=[], errText="You must accept the terms", labelFull="I accept the terms"), "tick", "accept"),
    (box(reqHow=["required-attribute"], labelFull="", legend="Please read our privacy notice"), "tick", "privacy"),
    (box(reqHow=["required-attribute"], labelFull="Yes, send me special offers"), "required-not-consent", None),
    (box(reqHow=["required-attribute"], labelFull="Text me updates"), "required-not-consent", None),
    (box(reqHow=[], labelFull="I agree to receive marketing emails and SMS"), "not-strictly-required", "agree"),   # optional: never
    (box(reqHow=[], labelFull="Send me offers"), "not-strictly-required", None),
])
def test_judge_checkbox(f, decision, wording):
    d, rec = judge_checkbox(f)
    assert d == decision and rec["wording"] == wording


def test_judge_checkbox_records_how_it_was_judged_required_and_what_else_the_label_mentions():
    d, rec = judge_checkbox(box(reqHow=["aria-required"], errText="This field is required",
                                labelFull='By checking "I Agree", I agree to receive communications, including text messages'))
    assert d == "tick"
    assert rec["required_by"] == ["aria-required", "validation-error: This field is required"]
    assert {"communications", "text messages"} <= set(rec["also_mentions"])


BASE = """<form><input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">%s
 <button type="submit">Send</button></form>"""


def fill(page, extra):
    page.set_content(BASE % extra)
    form = scan_frames(page)[0]
    res = fill_form(page, form, None, LOG)
    form.update(filled=res["filled"], consent_ticked=res["consent_ticked"])
    return form, res


def test_aria_required_consent_box_is_ticked(page):
    form, res = fill(page, '<input type="checkbox" id="t" aria-required="true"><label for="t">I acknowledge the privacy policy</label>')
    assert res["required_skipped"] == [] and page.locator("#t").is_checked()
    t = res["consent_ticked"][0]
    assert t["required_by"] == ["aria-required"] and t["wording"] == "acknowledge" and t["checked"] is True
    assert "I acknowledge the privacy policy" in t["label"]


def test_box_named_in_a_visible_validation_error_is_ticked(page):
    form, res = fill(page, '<input type="checkbox" id="t" aria-describedby="e"><label for="t">I agree to the terms</label>'
                           '<div id="e" class="error">You must agree to the terms</div>')
    assert page.locator("#t").is_checked()
    assert res["consent_ticked"][0]["required_by"] == ["validation-error: You must agree to the terms"]


def test_hidden_validation_error_does_not_make_a_box_required(page):
    form, res = fill(page, '<input type="checkbox" id="t" aria-describedby="e"><label for="t">I agree to the terms</label>'
                           '<div id="e" class="error" style="display:none">You must agree to the terms</div>')
    assert not page.locator("#t").is_checked() and res["consent_ticked"] == [] and res["required_skipped"] == []


def test_optional_marketing_and_sms_boxes_are_never_ticked(page):
    form, res = fill(page, '<label><input type="checkbox" name="sms"> I agree to receive SMS offers</label>'
                           '<label><input type="checkbox" name="news"> Send me the newsletter</label>')
    assert res["consent_ticked"] == [] and res["required_skipped"] == []
    assert not page.locator("[name=sms]").is_checked() and not page.locator("[name=news]").is_checked()


def test_required_box_without_consent_wording_is_not_ticked_and_blocks(page):
    form, res = fill(page, '<label><input type="checkbox" name="offers" aria-required="true"> Yes, send me special offers</label>')
    assert [r["reason"] for r in res["required_skipped"]] == ["required-checkbox-not-consent-wording"]
    assert res["required_skipped"][0]["required_by"] == ["aria-required"] and not page.locator("[name=offers]").is_checked()


def test_asterisk_in_the_label_counts_as_a_required_marker(page):
    form, res = fill(page, '<label><input type="checkbox" name="t"> I agree to the terms *</label>')
    assert page.locator("[name=t]").is_checked() and res["required_skipped"] == []
    assert res["consent_ticked"][0]["required_by"] == ["asterisk-or-required-text"]


def test_required_text_in_a_marker_element_next_to_the_box_counts(page):
    form, res = fill(page, '<div><input type="checkbox" id="t"><label for="t">I acknowledge the disclaimer</label><span class="req">(required)</span></div>')
    assert page.locator("#t").is_checked() and res["consent_ticked"][0]["required_by"] == ["asterisk-or-required-text"]


def test_a_required_class_on_the_box_is_not_a_marker_and_still_blocks(page):
    form, res = fill(page, '<label><input type="checkbox" name="t" class="required"> I agree to the terms</label>')
    assert not page.locator("[name=t]").is_checked()
    assert [r["reason"] for r in res["required_skipped"]] == ["required-checkbox-not-fillable"]


def test_browser_validity_state_counts_as_required(page):
    # required via a custom validity (no attribute, no asterisk): :invalid is the marker
    page.set_content(BASE % '<label><input type="checkbox" id="t" name="t"> I agree to the terms</label>'
                     '<script>document.getElementById("t").setCustomValidity("Please accept")</script>')
    form = scan_frames(page)[0]
    res = fill_form(page, form, None, LOG)
    assert page.locator("#t").is_checked() and res["consent_ticked"][0]["required_by"] == ["invalid-state"]


SCRIPTED = BASE % ('<label><input type="checkbox" id="t" name="t"> %s</label><script>'
                   'document.querySelector("form").addEventListener("input", () => {}); %s</script>')


def test_marker_added_by_script_after_the_form_opens_is_seen(page):
    # the scan sees a plain box; the page's script marks it required later (as on Rudy Luther / Fair Oaks), before the tick decision
    page.set_content(SCRIPTED % ("By checking I Agree, I agree to receive communications, including text messages", ""))
    form = scan_frames(page)[0]
    assert not next(f for f in form["group"]["fields"] if f["name"] == "t")["reqHow"]   # not required at scan time
    page.evaluate("document.getElementById('t').setAttribute('aria-required', 'true')")   # the late script
    res = fill_form(page, form, None, LOG)
    assert page.locator("#t").is_checked() and res["required_skipped"] == []
    assert res["consent_ticked"][0]["required_by"] == ["aria-required"] and "text messages" in res["consent_ticked"][0]["also_mentions"]


def test_marker_added_while_the_text_fields_are_filled_is_seen(page):
    # the script reacts to the first input event: required only once the user has started typing
    page.set_content(SCRIPTED % ("I understand", 'document.querySelector("[name=firstName]").addEventListener("input", () => '
                                 'document.getElementById("t").required = true)'))
    form = scan_frames(page)[0]
    assert not next(f for f in form["group"]["fields"] if f["name"] == "t")["reqHow"]
    res = fill_form(page, form, None, LOG)
    assert page.locator("#t").is_checked() and res["consent_ticked"][0]["required_by"][0] == "required-attribute"


def test_script_marked_optional_marketing_box_is_still_never_ticked(page):
    page.set_content(SCRIPTED % ("Send me special offers", 'setTimeout(() => document.getElementById("t").required = true, 50)'))
    form = scan_frames(page)[0]
    page.wait_for_timeout(300)
    res = fill_form(page, form, None, LOG)
    assert not page.locator("#t").is_checked()
    assert [r["reason"] for r in res["required_skipped"]] == ["required-checkbox-not-consent-wording"]


def test_a_box_that_never_becomes_required_stays_unticked(page):
    page.set_content(SCRIPTED % ("I agree to receive SMS offers", ""))
    res = fill_form(page, scan_frames(page)[0], None, LOG)
    assert not page.locator("#t").is_checked() and res["consent_ticked"] == [] and res["required_skipped"] == []


@pytest.mark.parametrize("style", ["display:none", "position:absolute;left:-9999px", "opacity:0;position:absolute"])
def test_hidden_or_offscreen_required_consent_box_is_never_ticked(page, style):
    form, res = fill(page, f'<label>I agree to the terms<input type="checkbox" name="t" required style="{style}"></label>')
    assert not page.locator("[name=t]").is_checked() and res["consent_ticked"] == []
    assert [r["reason"] for r in res["required_skipped"]] == ["required-checkbox-not-fillable"]


def test_form_intact_notices_a_ticked_box_that_was_unticked(page):
    form, res = fill(page, '<label><input type="checkbox" name="t" required> I agree to the terms</label>')
    assert form_intact(form) == (True, "intact")
    page.evaluate("document.querySelector('[name=t]').checked = false")
    assert form_intact(form) == (False, "a ticked required consent box was unticked")


# =============== 2. third-party lead POSTs ===============
PAGE = "https://www.dealer.example/inventory/new-2026-trax/"
THANKS = "Thank you! We'll be in touch shortly."


def post(url, status=200, ct="application/json", rct="application/json", rtype="fetch", lead=True, values=4):
    return NetCall("POST", url, status, rtype, ct, 90, ["email"], lead, resp_content_type=rct, lead_values=values)


@pytest.mark.parametrize("url,kind,why", [
    ("https://crm.vendor.example/api/v1/dealers/42/inquiries", "lead", "third-party json POST to a lead API"),
    ("https://p.api.orb.ee/leads/submit", "lead", "third-party json POST to a lead API"),
    ("https://api.vendor.example/v2/records", "lead", "third-party json POST"),     # form-shaped, carries the lead, not a tracker
    ("https://api.heap.example/h", "tracker", "beacon-style endpoint (/h)"),
    ("https://api.segment.example/v1/t", "tracker", "beacon-style endpoint (/t)"),
    ("https://rum.vendor.example/v1/events", "tracker", "beacon-style endpoint (events)"),
    ("https://api.mix.example/identify", "tracker", "beacon-style endpoint (identify)"),
    ("https://api.mix.example/v2/batch", "tracker", "beacon-style endpoint (batch)"),
    ("https://cdn.vendor.example/track/lead", "tracker", "tracker-looking URL (track)"),
    ("https://www.dealer.example/api/lead/save", "lead", "first-party json POST"),   # beacon words only count on third-party hosts
])
def test_third_party_posts_count_unless_beacon_shaped(url, kind, why):
    assert classify_post(post(url), PAGE) == (kind, why)


def test_a_vehicle_slug_containing_tracker_words_is_still_first_party_lead():
    c = post("https://www.dealer.example/new-2026-mustang-gt-track-pack-1FA6P8CF0T5100001/", ct="multipart/form-data; boundary=x")
    assert classify_post(c, PAGE) == ("lead", "first-party multipart POST")


@pytest.mark.parametrize("status,counted", [(200, True), (201, True), (202, True), (301, True), (302, True), (303, True),
                                            (400, False), (404, False), (500, False)])
def test_third_party_lead_post_status_rule(status, counted):
    c = post("https://crm.vendor.example/api/leads", status=status)
    v = evaluate(Observation(calls=[c], url_before=PAGE, url_after=PAGE, new_lines=[THANKS], form_after=False))
    assert ("http_post_ok" in v.signals) is counted
    if counted:
        assert v.status == "CONFIRMED" and v.evidence["lead_post"]["url"] == c.url
        assert "lead POST went to a third-party host (crm.vendor.example)" in v.caveats


def test_third_party_post_with_an_image_response_is_a_tracker():
    c = post("https://crm.vendor.example/api/leads", rct="image/gif")
    v = evaluate(Observation(calls=[c], url_before=PAGE, url_after=PAGE, new_lines=[THANKS], form_after=False))
    assert "http_post_ok" not in v.signals and v.status == "SUBMITTED_UNCONFIRMED"


def test_third_party_beacon_alone_never_confirms():
    c = post("https://api.mix.example/v1/events")
    v = evaluate(Observation(calls=[c], url_before=PAGE, url_after=PAGE, new_lines=[THANKS], form_after=False))
    assert v.status == "SUBMITTED_UNCONFIRMED" and v.evidence["not_counted_posts"][0]["kind"] == "tracker"


def test_a_counted_third_party_post_alone_is_still_one_signal_not_confirmed():
    c = post("https://crm.vendor.example/api/leads")
    v = evaluate(Observation(calls=[c], url_before=PAGE, url_after=PAGE, new_lines=[], form_after=True))
    assert v.signals == ["http_post_ok"] and v.status != "CONFIRMED"


# =============== 3. inventory index of model groups ===============
VIN = "2HKRS4H41VH404371"


def item(href, text="", region="body", shown=True, card=""):
    return {"href": href, "text": text, "region": region, "shown": shown, "cardText": card}


INV = "https://www.dealer.example/inventory/new"
TILES = [
    item("https://www.dealer.example/inventory/new/honda/hr-v?paymenttype=finance&years=2027&instock=true", "12 2027 Honda HR-V Finance starting at $398/Month"),
    item("https://www.dealer.example/inventory/new/honda/cr-v?paymenttype=finance&years=2027&instock=true", "72 2027 Honda CR-V Finance starting at $498/Month"),
    item("https://www.dealer.example/inventory/new?model=Pilot&year=2026", "2026 Honda Pilot"),
    item("https://www.dealer.example/inventory/new/honda/civic?years=2027", "9 2027 Honda Civic", region="nav"),
    item("https://www.dealer.example/inventory/new/finance-specials?years=2027", "2027 offers"),
    item("https://www.dealer.example/inventory/new/honda/accord?years=2027", "40 2027 Honda Accord", shown=False),
    item("https://other.example/inventory/new/honda/cr-v?years=2027", "99 2027 Honda CR-V"),
    item("https://www.dealer.example/inventory/new?page=2", "2"),
    item("https://www.dealer.example/service/", "Service"),
]


def test_model_group_tiles_are_not_vehicle_links_but_are_sub_listings():
    assert rank_vehicle_links(TILES, INV) == []
    subs = sub_listings(TILES, INV)
    assert [(s["url"].split("dealer.example")[1].split("?")[0], s["vehicle_count"]) for s in subs] == [
        ("/inventory/new/honda/cr-v", 72), ("/inventory/new/honda/hr-v", 12), ("/inventory/new", 0)]


def test_vehicle_links_with_a_vin_are_never_sub_listings():
    subs = sub_listings([item(f"https://www.dealer.example/inventory/new/{VIN}?years=2027", "2027 Honda CR-V")], INV)
    assert subs == []


SITE = {
    "/inventory/new": "<html><title>New Inventory</title><body><h1>Results: 84 Vehicles</h1>"
                      '<a class="vehicle-box" href="/inventory/new/honda/hr-v?paymenttype=finance&years=2027">12 2027 Honda HR-V Finance starting at $398/Month</a>'
                      '<a class="vehicle-box" href="/inventory/new/honda/cr-v?paymenttype=finance&years=2027">72 2027 Honda CR-V Finance starting at $498/Month</a>'
                      "</body></html>",
    "/inventory/new/honda/cr-v": "<html><title>New CR-V</title><body><h1>72 New Honda CR-V</h1>"
                                 f'<div class="vehicle-card"><a href="/viewdetails/new/{VIN.lower()}/2027-honda-cr-v-suv?type=finance">2027 Honda CR-V EX</a><p>$36,450</p></div>'
                                 "</body></html>",
    f"/viewdetails/new/{VIN.lower()}/2027-honda-cr-v-suv": f"<html><title>2027 Honda CR-V EX</title><body><h1>2027 Honda CR-V EX</h1><p>VIN {VIN}</p><p>$36,450</p></body></html>",
}


class StubEv:
    log = LOG

    def screenshot(self, page, name):
        return None


def routed(browser, site):
    ctx = browser.new_context(viewport={"width": 1200, "height": 900})
    seen = []

    def handler(route):
        path = route.request.url.split("dealer.test")[1].split("?")[0]
        seen.append(path)
        body = site.get(path)
        route.fulfill(status=200 if body else 404, content_type="text/html", body=body or "<h1>nf</h1>")
    ctx.route("http://dealer.test/**", handler)
    return ctx, ctx.new_page(), seen


def test_find_vehicle_descends_one_level_from_a_model_group_index(browser):
    ctx, pg, seen = routed(browser, SITE)
    try:
        pg.goto("http://dealer.test/inventory/new")
        res = find_vehicle(pg, "http://dealer.test/inventory/new", StubEv())
        assert res.ok and res.reason == "OK_LINK"
        v = res.detail["vehicle"]
        assert v["vin"] == VIN and "via-sub-listing" in v["heuristics"] and "path:vehicle-details" in v["heuristics"]
        sub = res.detail["attempts"][0]
        assert sub["source"] == "sub-listing" and sub["vehicle_count"] == 72 and "/honda/cr-v" in sub["url"] and sub["rejected"] is None
        assert "/inventory/new/honda/hr-v" not in seen   # the bigger group was tried first and had vehicles
    finally:
        ctx.close()


def test_find_vehicle_gives_up_after_two_empty_sub_listings(browser):
    site = dict(SITE)
    site["/inventory/new"] = SITE["/inventory/new"].replace("</body>",
        '<a class="vehicle-box" href="/inventory/new/honda/pilot?years=2026">5 2026 Honda Pilot</a></body>')
    site["/inventory/new/honda/cr-v"] = "<html><body><h1>No matches</h1></body></html>"
    site["/inventory/new/honda/hr-v"] = "<html><body><h1>No matches</h1></body></html>"
    ctx, pg, seen = routed(browser, site)
    try:
        pg.goto("http://dealer.test/inventory/new")
        res = find_vehicle(pg, "http://dealer.test/inventory/new", StubEv())
        assert not res.ok and res.reason == "NO_VEHICLE_FOUND"
        subs = [a for a in res.detail["attempts"] if a.get("source") == "sub-listing"]
        assert len(subs) == 2 and all(a["rejected"] == "no-vehicle-links" for a in subs)
        assert "/inventory/new/honda/pilot" not in seen   # at most two tries
    finally:
        ctx.close()


def test_a_normal_inventory_page_never_descends(browser):
    site = {"/inventory/new": SITE["/inventory/new/honda/cr-v"], **{k: v for k, v in SITE.items() if k.startswith("/viewdetails")}}
    ctx, pg, seen = routed(browser, site)
    try:
        pg.goto("http://dealer.test/inventory/new")
        res = find_vehicle(pg, "http://dealer.test/inventory/new", StubEv())
        assert res.ok and "via-sub-listing" not in res.detail["vehicle"]["heuristics"]
        assert not any(a.get("source") == "sub-listing" for a in res.detail["attempts"])
    finally:
        ctx.close()


# =============== 4. first-party lead POST rule: no logging/telemetry paths, 3 of our 4 values, or the form's own POST ===============
import json as _json
import os as _os
from leadbot.verify import count_lead_values, logging_path_token, lead_value_count, pick_lead_post


@pytest.mark.parametrize("path,tok", [
    ("/api/LogConsumer/SaveCosnumerEvents", "log"), ("/api/events/lead", "events"), ("/v1/log", "log"), ("/api/telemetry/send", "telemetry"),
    ("/api/metrics", "metrics"), ("/ConsumerEvents/save", "events"), ("/api/saveconsumerevents", "saveconsumerevents"),
    ("/api/lead/save/abc", ""), ("/api/loglead/save", ""), ("/api/gateway/dealers/214/crm/forms", ""), ("/form/confirm.htm", ""),
    ("/api/catalog/lead", ""), ("/api/dialogue/submit", ""),     # "log" inside a word is not a token
])
def test_logging_path_token(path, tok):
    assert logging_path_token(path) == tok


def test_first_party_logging_post_is_excluded_even_when_it_carries_all_four_values():
    c = post("https://www.dealer.example/api/LogConsumer/SaveCosnumerEvents", status=202)
    assert classify_post(c, PAGE) == ("other", "first-party POST to a logging/telemetry path (log)")
    v = evaluate(Observation(calls=[c], url_before=PAGE, url_after=PAGE, new_lines=[THANKS], form_after=False))
    assert "http_post_ok" not in v.signals and v.status == "SUBMITTED_UNCONFIRMED"
    assert v.evidence["not_counted_posts"] == [{"url": c.url, "status": 202, "kind": "other",
                                                "why": "first-party POST to a logging/telemetry path (log)"}]
    assert any("not counted: first-party POST to a logging/telemetry path" in x for x in v.caveats)


@pytest.mark.parametrize("values,kind", [(4, "lead"), (3, "lead"), (2, "other"), (1, "other"), (0, "other")])
def test_first_party_post_needs_three_of_our_four_values(values, kind):
    c = post("https://www.dealer.example/api/lead/save", values=values)
    assert classify_post(c, PAGE)[0] == kind
    if kind == "other":
        assert classify_post(c, PAGE)[1] == f"first-party POST carries only {values} of our 4 lead values"


def test_the_forms_own_post_to_the_page_counts_without_the_value_count():
    c = post(PAGE, status=404, ct="multipart/form-data; boundary=x", values=0)    # gform: field names are input_1.. so nothing to count
    assert classify_post(c, PAGE) == ("lead", "first-party multipart POST (the form's own submit)")
    c2 = post("https://www.dealer.example/inventory/new-2026-other-car/", ct="multipart/form-data; boundary=x", values=0)
    assert classify_post(c2, PAGE)[0] == "other"       # a POST to a different page is not the form's own


def test_recordings_without_a_measured_count_fall_back_to_field_names():
    c = NetCall("POST", "https://www.dealer.example/api/lead/save", 200, "xhr", "application/json", 90,
                ["FirstName", "LastName", "EmailAddress", "PhoneNumber", "Vin"], True)
    assert c.lead_values is None and lead_value_count(c) == 4 and classify_post(c, PAGE)[0] == "lead"
    c.post_keys = ["EmailAddress", "Vin"]
    assert lead_value_count(c) == 1 and classify_post(c, PAGE)[0] == "other"


@pytest.mark.parametrize("body,n", [
    ('{"FirstName":"Test","LastName":"Lead","EmailAddress":"test@gmail.com","PhoneNumber":"847-654-3210"}', 4),
    ("firstName=Test&lastName=Lead&email=test%40gmail.com&phone=%28847%29+654-3210", 4),
    ('{"name":"Test Lead","email":"test@gmail.com","phone":"8476543210"}', 4),             # full name counts as first and last
    ('{"Email":"test@gmail.com","Phone":"847-654-3210","Comments":"Test inquiry - please disregard."}', 2),   # message is not a name
    ('{"FirstName":"Test","LastName":"Lead"}', 2), ("", 0),
    ('--x\r\nContent-Disposition: form-data; name="a"\r\n\r\nTest\r\n--x\r\nContent-Disposition: form-data; name="b"\r\n\r\nLead\r\n--x--', 2),
])
def test_count_lead_values(body, n):
    assert count_lead_values(body) == n


def test_pick_lead_post_prefers_the_dealers_own_post_over_a_third_party_one_for_evidence():
    own, third = post("https://www.dealer.example/api/lead/save"), post("https://crm.vendor.example/api/leads")
    o = Observation(calls=[own, third], url_before=PAGE, url_after=PAGE)
    assert pick_lead_post(o) is own
    assert pick_lead_post(Observation(calls=[third], url_before=PAGE, url_after=PAGE)) is third


RICHFIELD = _os.path.join(_os.path.dirname(__file__), "fixtures", "replays", "richfield.json")


def _richfield():
    fx = _json.load(open(RICHFIELD, encoding="utf-8"))
    return fx, Observation(calls=[NetCall(**c) for c in fx["calls"]], url_before=fx["url_before"], url_after=fx["url_after"],
                           new_lines=fx["new_lines"], form_before=fx["form_before"], form_after=fx["form_after"])


def test_richfield_replay_excludes_the_consumer_event_log_but_the_real_lead_post_still_counts():
    fx, o = _richfield()
    v = evaluate(o)
    assert v.status == "CONFIRMED" and v.signals == ["http_post_ok", "thanks_text", "form_gone"]
    assert v.evidence["lead_post"]["url"].endswith("/api/loglead/save") and v.evidence["lead_post"]["counted"] is True   # the real one
    assert {"url": next(c["url"] for c in fx["calls"] if "LogConsumer" in c["url"]), "status": 202, "kind": "other",
            "why": "first-party POST to a logging/telemetry path (log)"} in v.evidence["not_counted_posts"]
    assert "lead POST went to a third-party host (p.api.orb.ee)" in v.caveats


def test_richfield_is_unconfirmed_if_the_only_counted_post_was_the_event_log():
    fx, o = _richfield()
    keep = [c for c in o.calls if "LogConsumer" in c.url]
    v = evaluate(Observation(**{**o.__dict__, "calls": keep}))
    assert "http_post_ok" not in v.signals and v.status == "SUBMITTED_UNCONFIRMED" and v.reason == "UI-only confirmation, no lead POST seen"


def test_replay_runs_script_rebuilds_a_run_folder_and_reports_changes(tmp_path):
    import sys
    sys.path.insert(0, str(_os.path.dirname(_os.path.dirname(__file__))))
    from replay_runs import replay
    fx, o = _richfield()
    d = tmp_path / "20260101-000000_x.com"
    d.mkdir()
    (d / "submit_network.json").write_text(_json.dumps({"calls": fx["calls"]}))
    (d / "result.json").write_text(_json.dumps({"live": True, "vehicle": {"url": fx["url_before"]}, "input_url": "https://x.com/"}))
    (d / "verdict.json").write_text(_json.dumps({"status": "CONFIRMED", "reason": "", "signals": ["http_post_ok", "thanks_text", "form_gone"],
                                                  "evidence": {}, "negatives": {}}))
    rows = replay(tmp_path)
    assert len(rows) == 1 and rows[0]["changed"] is False and rows[0]["new_status"] == "CONFIRMED"


# =============== 5. final required-consent re-check right before the submit click ===============
from leadbot.form import final_consent_check


def prepared(page, extra):
    page.set_content(BASE % extra)
    form = scan_frames(page)[0]
    res = fill_form(page, form, None, LOG)
    form.update(filled=res["filled"], consent_ticked=res["consent_ticked"])
    return form


def test_final_check_ticks_a_box_that_became_required_after_the_fill(page):
    form = prepared(page, '<label><input type="checkbox" id="t" name="t"> I understand</label>')
    assert not page.locator("#t").is_checked() and form["consent_ticked"] == []
    page.evaluate("document.getElementById('t').setAttribute('aria-required', 'true')")      # the late marker (Fair Oaks)
    ok, why = final_consent_check(page, form, LOG)
    assert ok and page.locator("#t").is_checked() and why == "1 required consent box(es) ticked"
    rec = form["consent_ticked"][0]
    assert rec["stage"] == "pre-submit" and rec["required_by"] == ["aria-required"] and rec["wording"] == "understand" and rec["checked"]


def test_final_check_never_ticks_optional_or_marketing_boxes(page):
    form = prepared(page, '<label><input type="checkbox" id="a" name="a"> I agree to receive SMS offers</label>'
                          '<label><input type="checkbox" id="b" name="b"> Send me the newsletter</label>')
    ok, why = final_consent_check(page, form, LOG)
    assert ok and why == "no required checkbox" and form["consent_ticked"] == []
    assert not page.locator("#a").is_checked() and not page.locator("#b").is_checked()


def test_final_check_refuses_when_a_late_required_box_is_not_consent_wording(page):
    form = prepared(page, '<label><input type="checkbox" id="t" name="t"> Yes, send me special offers</label>')
    page.evaluate("document.getElementById('t').required = true")
    ok, why = final_consent_check(page, form, LOG)
    assert not ok and "required-checkbox-not-consent-wording" in why and not page.locator("#t").is_checked()


def test_final_check_never_touches_hidden_boxes_and_skips_already_ticked_ones(page):
    form = prepared(page, '<label><input type="checkbox" id="h" name="h" style="display:none"> I agree to the terms</label>'
                          '<label><input type="checkbox" id="c" name="c" required> I agree to the privacy policy</label>')
    assert page.locator("#c").is_checked() and len(form["consent_ticked"]) == 1
    page.evaluate("document.getElementById('h').required = true")
    ok, why = final_consent_check(page, form, LOG)
    assert ok and why == "no unticked visible checkbox" and not page.locator("#h").is_checked() and len(form["consent_ticked"]) == 1


# =============== 6. required-TEXT marker: negated / optional wordings never count (Gustman's TCPA box) ===============
from leadbot.form import text_marker


@pytest.mark.parametrize("text", [
    "By clicking this box, I agree to receive in-person or automated telemarketing calls and texts from Gustman Chevrolet at the number I entered. I understand that my consent is not required for purchase.",
    "I agree to receive texts (optional)", "I agree to the terms - optional", "Optional: send me offers",
    "Consent is not mandatory", "Providing consent is not required to buy a vehicle", "No consent is required to purchase",
    "This field is non-required", "consent isn't required", "Agreement is never required for purchase*",
])
def test_negated_or_optional_wording_is_not_a_required_marker(text):
    assert text_marker(text) is False


@pytest.mark.parametrize("text", [
    "I agree to the terms *", "I agree (required)", "Required: I agree to the terms", "I understand*", "Terms and conditions - required",
    "I acknowledge the privacy policy (Required)",
])
def test_real_required_markers_still_count(text):
    assert text_marker(text) is True


def test_no_marker_at_all_is_not_required():
    assert text_marker("I agree to the terms") is False and text_marker("") is False


@pytest.mark.parametrize("label", [
    "I agree to receive in-person or automated telemarketing calls and texts. I understand that my consent is not required for purchase.",
    "I agree to receive texts (optional)", "I agree to the newsletter, not mandatory",
])
def test_page_optional_wording_box_is_not_ticked_and_does_not_block(page, label):
    form, res = fill(page, f'<label><input type="checkbox" name="t"> {label}</label>')
    assert not page.locator("[name=t]").is_checked() and res["consent_ticked"] == [] and res["required_skipped"] == []


def test_page_optional_wording_beats_a_trailing_asterisk_footnote(page):
    form, res = fill(page, '<label><input type="checkbox" name="t"> I agree to calls and texts. My consent is not required for purchase.*</label>')
    assert not page.locator("[name=t]").is_checked() and res["consent_ticked"] == []


def test_page_optional_marker_element_next_to_the_box(page):
    form, res = fill(page, '<div><input type="checkbox" id="t" name="t"><label for="t">I agree to the terms</label><span>(optional)</span></div>')
    assert not page.locator("#t").is_checked() and res["consent_ticked"] == []


def test_page_attribute_marker_still_ticks_even_if_the_label_mentions_optional_elsewhere(page):
    form, res = fill(page, '<label><input type="checkbox" name="t" required> I agree to the terms. Marketing texts are optional.</label>')
    assert page.locator("[name=t]").is_checked() and res["consent_ticked"][0]["required_by"][0] == "required-attribute"


@pytest.mark.parametrize("html,how", [
    ('<label><input type="checkbox" name="t"> I agree to the terms *</label>', ["asterisk-or-required-text"]),
    ('<label><input type="checkbox" name="t"> I agree to the terms (required)</label>', ["asterisk-or-required-text"]),
    ('<label><input type="checkbox" name="t" aria-required="true"> I agree to the terms</label>', ["aria-required"]),
    ('<label><input type="checkbox" name="t" required> I agree to the terms</label>', ["required-attribute", "invalid-state"]),
])
def test_page_real_required_markers_tick(page, html, how):
    form, res = fill(page, html)
    assert page.locator("[name=t]").is_checked() and res["consent_ticked"][0]["required_by"] == how


def test_another_fields_asterisk_does_not_make_this_box_required(page):
    # a required text field with an asterisk sits next to an optional checkbox in the same small wrapper
    page.set_content('<form><div><label for="n">Name *</label><input id="n" name="firstName"></div>'
                     '<input name="lastName"><input type="email" name="email"><input type="tel" name="phone">'
                     '<div><input type="checkbox" name="t" id="t"><label for="t">I agree to the terms</label></div>'
                     '<button type="submit">Send</button></form>')
    form = scan_frames(page)[0]
    res = fill_form(page, form, None, LOG)
    assert not page.locator("#t").is_checked() and res["consent_ticked"] == []
