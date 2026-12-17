"""Evidence-only additions: where/what the thank-you text was, and the lead POST's response body.
None of this changes a verdict (tests below assert that)."""
import glob
import json
import os
import time

import pytest

from leadbot.verify import (MAX_BODY_BYTES, NetCall, Observation, _shape_and_keys, all_signals_evidence, analyze_body,
                            classify_post, evaluate, sanitize_snippet, site_of, tracker_reason)
from test_hang import dealer, run_cli  # noqa: F401 - fixtures/helpers for the real-process test
from test_live import mock, result_json  # noqa: F401

THANKS = "Thank You! An Experienced Internet Manager Will Contact You Shortly"


def lead_call(**kw):
    return NetCall("POST", "https://d.example/api/lead/save/abc?token=1", 200, "xhr", "application/json", 90, ["Email"], True, lead_values=4, **kw)


# ---------------- thanks_text evidence ----------------
@pytest.mark.parametrize("where", ["modal", "page", "iframe"])
def test_thanks_text_evidence_names_phrase_pattern_and_location(where):
    o = Observation(calls=[lead_call()], new_lines=[THANKS], line_where={THANKS: where}, form_after=False)
    v = evaluate(o)
    t = v.evidence["thanks_text"]
    assert v.status == "CONFIRMED" and t["phrase"] == "Thank You" and t["pattern"] == "thank_you" and t["where"] == where
    assert t["line"] == THANKS and "thank" in t["pattern_regex"]
    assert json.loads(json.dumps(v.to_dict()))["evidence"]["thanks_text"]["where"] == where


def test_other_thanks_patterns_are_named():
    v = evaluate(Observation(new_lines=["Your request has been submitted."]))
    assert v.evidence["thanks_text"]["pattern"] == "has_been_sent" and v.evidence["thanks_text"]["where"] == "page"


def test_no_thanks_text_no_thanks_evidence():
    assert "thanks_text" not in evaluate(Observation(calls=[lead_call()])).evidence


# ---------------- body analysis (pure) ----------------
@pytest.mark.parametrize("text,ct,ok,reject", [
    ('{"Success": true, "id": 7}', "application/json", True, False),
    ('{"success": false}', "application/json", False, True),
    ('{"error": "bad"}', "application/json", False, True),
    ('{"errors": ["x"]}', "application/json", False, False),      # failure evidence, but not the narrow rule
    ('{"status": "saved"}', "application/json", True, False),
    ('{"id": 7}', "application/json", True, False),                    # an ID-like field came back: evidence of a created record
    ('{"leadId":59174743,"internalId":"210ab7a1","leadSource":"Website"}', "application/json; charset=utf-8", True, False),  # the real Naperville body
    ('{"leadId": 5, "error": "duplicate"}', "application/json", False, True),   # an error marker beats an id
    ('{"leadId": 0}', "application/json", None, False),
    ('{"leadId": null, "message": "x"}', "application/json", None, False),
    ('{"data": {"id": 7}}', "application/json", None, False),         # only top-level fields count
    ('{"message": "queued"}', "application/json", None, False),
    ("<html><body>Error: lead not saved</body></html>", "text/html", False, False),
    ("<html><body>Thank you, received</body></html>", "text/html", True, False),
    ("", "text/plain", None, False),
])
def test_analyze_body(text, ct, ok, reject):
    assert analyze_body(text, ct) == (ok, reject)


def test_snippet_is_short_tagless_and_free_of_lead_values():
    raw = ('<script>var x=1</script><p>Saved   for "Test" "Lead" at test@gmail.com, (847) 654-3210 / 847-654-3210 / test%40gmail.com. '
           'Test inquiry - please disregard.</p>' + "pad " * 500)
    s = sanitize_snippet(raw)
    assert len(s) <= 200 and "<" not in s and "var x" not in s
    for v in ("test@gmail.com", "654-3210", "654", "test%40gmail.com", "please disregard", '"Test"', '"Lead"'):
        assert v not in s
    assert "[lead-value]" in s


def test_body_evidence_never_changes_the_verdict_but_flags_the_conflict():
    base = dict(new_lines=[THANKS], form_after=False)
    good = evaluate(Observation(calls=[lead_call(body_ok=True)], **base))
    bad = evaluate(Observation(calls=[lead_call(body_ok=False)], **base))   # failure-looking body, NOT the narrow rule
    assert good.status == bad.status == "CONFIRMED" and good.signals == bad.signals
    assert "signals_conflict" not in good.evidence and "signals_conflict" in bad.evidence
    rejected = evaluate(Observation(calls=[lead_call(body_ok=False, explicit_reject=True)], **base))
    assert "http_post_ok" not in rejected.signals       # the pre-existing narrow JSON rule is unchanged


# ---------------- against the mock dealership ----------------
def test_lead_post_response_is_recorded_with_redacted_snippet_and_modal_location(mock):
    mock["lead_body"] = '{"success": true, "echo": "test@gmail.com 847-654-3210", "note": "Saved for Test Lead"}'
    res, d = mock["run"]()
    ev = json.loads((d / "verdict.json").read_text())["evidence"]
    lp = ev["lead_post"]
    assert res.status == "CONFIRMED" and lp["status"] == 200 and lp["body_ok"] is True and lp["content_type"].startswith("application/json")
    assert lp["url"].endswith("/api/lead") and "[lead-value]" in lp["body_snippet"]
    assert "test@gmail.com" not in lp["body_snippet"] and "654" not in lp["body_snippet"]
    assert ev["thanks_text"]["where"] == "modal" and ev["thanks_text"]["phrase"].lower().startswith("thank")
    net = json.loads((d / "submit_network.json").read_text())["calls"]
    assert "test@gmail.com" not in json.dumps(net)


def test_thanks_in_an_iframe_form_is_located_as_iframe(mock):
    mock["framed"] = True
    res, d = mock["run"]()
    assert json.loads((d / "verdict.json").read_text())["evidence"]["thanks_text"]["where"] == "iframe"


def test_failure_body_with_thanks_page_records_conflict_and_keeps_the_verdict(mock):
    mock["lead_ct"], mock["lead_body"] = "text/html", "<html><body>Error: your lead was not saved</body></html>"
    res, d = mock["run"]()
    ev = json.loads((d / "verdict.json").read_text())["evidence"]
    assert res.status == "CONFIRMED"                         # decided by the signal rules, not the body
    assert ev["lead_post"]["body_ok"] is False and "signals_conflict" in ev
    assert result_json(d)["verdict"]["evidence"]["signals_conflict"]


def test_json_success_false_still_stops_http_post_ok_as_before(mock):
    mock["lead_body"] = '{"success": false}'
    res, d = mock["run"]()
    assert "http_post_ok" not in res.signals


# ---------------- real-process: a huge body is skipped ----------------
def test_huge_response_body_is_skipped_not_read_and_the_run_finishes(dealer, tmp_path):
    t0 = time.time()
    p, d, r, led, _ = run_cli(dealer, tmp_path, "huge_body", verify_budget=40)
    lp = r["verdict"]["evidence"]["lead_post"]
    assert "skipped" in lp["body_note"] and lp["body_snippet"] == "" and lp["body_ok"] is None and lp["bytes"] == 50_000_000
    assert r["status"] == "SUBMITTED_UNCONFIRMED" and "http_post_ok" in r["signals"]   # one signal only: honest, unconfirmed
    assert r["verdict"]["negatives"].get("stalled_in") is None                            # no watchdog needed
    assert MAX_BODY_BYTES < 50_000_000


def test_body_ok_true_never_adds_a_signal_or_changes_the_verdict():
    o = dict(new_lines=[], form_after=True)
    quiet = evaluate(Observation(calls=[lead_call(body_ok=None)], **o))
    ided = evaluate(Observation(calls=[lead_call(body_ok=True)], **o))
    assert quiet.status == ided.status == "SUBMITTED_UNCONFIRMED" and quiet.signals == ided.signals == ["http_post_ok"]


# ---------------- every signal is always recorded, and the verdict agrees with it ----------------
def test_all_signals_helper_is_consistent_with_the_verdict():
    o = Observation(calls=[lead_call()], new_lines=[THANKS], line_where={THANKS: "modal"}, form_after=False,
                    url_before="https://d.example/v", url_after="https://d.example/thank-you/")
    v = evaluate(o)
    sig = all_signals_evidence(v.signals, {"form_gone": 0.2, "http_post_ok": 0.4}, o)
    assert v.status == "CONFIRMED" and set(v.signals) == {"http_post_ok", "thanks_text", "thanks_url", "form_gone"}
    assert {n for n, e in sig.items() if e["fired"]} == set(v.signals)                       # fired  <=>  in verdict.signals
    assert sig["form_gone"]["first_seen_s"] == 0.2 and sig["thanks_url"]["first_seen_s"] is None
    assert sig["thanks_text"]["phrase"] == "Thank You" and sig["thanks_text"]["where"] == "modal" and sig["thanks_url"]["url_after"].endswith("/thank-you/")
    assert sig["http_post_ok"]["post"]["status"] == 200
    none = all_signals_evidence([], {}, Observation())
    assert all(none[n] == {"fired": False, "first_seen_s": None} for n in none) and set(none) == {"http_post_ok", "thanks_text", "thanks_url", "form_gone"}


def test_every_verdict_json_lists_all_four_signals_and_agrees_with_signals(mock):
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    sig = v["evidence"]["all_signals"]
    assert set(sig) == {"http_post_ok", "thanks_text", "thanks_url", "form_gone"} and {n for n, e in sig.items() if e["fired"]} == set(v["signals"])
    assert v["evidence"]["lead_post"]["status"] == 200                                       # top-level lead_post evidence whenever the POST arrived


# ---------------- CONFIRMED needs a signal that is not just page UI ----------------
def calls_with(status):
    return [lead_call()] if status == 200 else [NetCall("POST", "https://d.example/api/lead", status, "xhr", "application/json", 90, ["Email"], True)]


def test_ui_only_signals_without_a_lead_post_are_unconfirmed():
    v = evaluate(Observation(new_lines=[THANKS], form_after=False))
    assert v.status == "SUBMITTED_UNCONFIRMED" and v.reason == "UI-only confirmation, no lead POST seen" and v.signals == ["thanks_text", "form_gone"]


def test_a_post_that_does_not_carry_our_lead_does_not_rescue_ui_only_signals():
    beacon = NetCall("POST", "https://analytics.example/collect", 200, "xhr", "text/plain", 50, ["en"], False)
    assert evaluate(Observation(calls=[beacon], new_lines=[THANKS], form_after=False)).status == "SUBMITTED_UNCONFIRMED"


@pytest.mark.parametrize("status", [400, 403, 404, 422, 500, 503])
def test_failed_lead_post_plus_a_thank_you_is_never_confirmed(status):
    v = evaluate(Observation(calls=calls_with(status), new_lines=[THANKS], form_after=False))
    assert v.status != "CONFIRMED" and "http_post_ok" not in v.signals


@pytest.mark.parametrize("status", [200, 201, 301, 302, 303])
def test_lead_post_2xx_or_post_redirect_plus_ui_signal_confirms(status):
    c = NetCall("POST", "https://d.example/api/lead", status, "xhr", "application/json", 90, ["Email"], True)
    assert evaluate(Observation(calls=[c], new_lines=[], form_after=False)).status == "CONFIRMED"      # http_post_ok + form_gone


def test_thanks_url_counts_as_a_non_ui_signal():
    v = evaluate(Observation(new_lines=[], form_after=False, url_before="https://d.example/v", url_after="https://d.example/thank-you/"))
    assert v.status == "CONFIRMED" and v.signals == ["thanks_url", "form_gone"]
    assert evaluate(Observation(new_lines=[THANKS], form_after=True, url_before="https://d.example/v", url_after="https://d.example/thank-you/")).status == "CONFIRMED"


def test_sticky_ui_signal_stays_seen_but_http_post_ok_is_always_recomputed():
    late_reject = lead_call(explicit_reject=True)
    v = evaluate(Observation(calls=[late_reject], new_lines=[THANKS], form_after=False, seen_signals=["http_post_ok", "thanks_text"]))
    assert "http_post_ok" not in v.signals and v.status == "SUBMITTED_UNCONFIRMED"
    v2 = evaluate(Observation(calls=[lead_call()], new_lines=[], form_after=True, seen_signals=["thanks_text"]))   # the toast vanished again
    assert v2.status == "CONFIRMED" and v2.signals == ["http_post_ok", "thanks_text"]


# ---------------- offline replays of the four recorded live runs: all must still be CONFIRMED ----------------
REPLAYS = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "fixtures", "replays", "*.json")))


def load_replay(path):
    fx = json.load(open(path, encoding="utf-8"))
    obs = Observation(calls=[NetCall(**c) for c in fx["calls"]], url_before=fx["url_before"], url_after=fx["url_after"],
                      new_lines=fx["new_lines"], form_before=fx["form_before"], form_after=fx["form_after"])
    return fx, obs


def test_all_six_recorded_live_runs_are_present():
    assert [os.path.basename(p) for p in REPLAYS] == ["autonation_honda.json", "courtesy.json", "legacy_toyota.json", "lenzen.json", "naperville.json", "richfield.json"]


@pytest.mark.parametrize("path", REPLAYS, ids=[os.path.basename(p)[:-5] for p in REPLAYS])
def test_replays_are_full_call_lists_with_real_page_urls(path):
    fx, obs = load_replay(path)
    assert "dealer.example" not in fx["url_before"] and fx["url_before"].startswith("https://www.")
    assert len(fx["calls"]) > 1 or fx["site"] == "legacy_toyota" and len(fx["calls"]) == 7
    assert "test@gmail.com" not in json.dumps(fx) and "654-3210" not in json.dumps(fx)


def test_courtesy_replay_stays_confirmed_without_the_beacon_and_records_the_404():
    fx, obs = load_replay(os.path.join(os.path.dirname(__file__), "fixtures", "replays", "courtesy.json"))
    v = evaluate(obs)
    assert v.status == "CONFIRMED" and v.signals == ["thanks_text", "thanks_url", "form_gone"]    # thanks_url is the non-UI signal
    assert "http_post_ok" not in v.signals                                                         # the Tealium GIF no longer counts
    lp = v.evidence["lead_post"]
    assert lp["status"] == 404 and "courtesychev.com/inventory/" in lp["url"] and lp["counted"] is False
    assert "tealium" not in lp["url"]
    nc = v.evidence["not_counted_posts"]
    assert any("tealiumiq.com" in x["url"] and x["kind"] == "tracker" for x in nc)
    assert "form POST returned 404" in v.caveats and any("tracker beacons" in c for c in v.caveats)
    assert json.loads(json.dumps(v.to_dict()))["caveats"] == v.caveats                            # top-level key in verdict.json


def test_courtesy_beacon_alone_with_thank_you_text_and_no_url_change_is_unconfirmed():
    fx, obs = load_replay(os.path.join(os.path.dirname(__file__), "fixtures", "replays", "courtesy.json"))
    beacons = [c for c in obs.calls if "tealiumiq" in c.url]
    assert beacons and all(c.carries_lead for c in beacons)                 # the beacon really did echo the lead data
    o = Observation(calls=beacons, url_before=obs.url_before, url_after=obs.url_before, new_lines=obs.new_lines,
                    form_before=True, form_after=False)
    v = evaluate(o)
    assert v.status == "SUBMITTED_UNCONFIRMED" and v.reason == "UI-only confirmation, no lead POST seen"
    assert v.signals == ["thanks_text", "form_gone"] and "lead_post" not in v.evidence
    assert "lead POST not observed" in v.caveats


@pytest.mark.parametrize("path", REPLAYS, ids=[os.path.basename(p)[:-5] for p in REPLAYS])
def test_recorded_live_run_still_evaluates_to_confirmed(path):
    fx, obs = load_replay(path)
    v = evaluate(obs)
    assert v.status == "CONFIRMED" and sorted(v.signals) == fx["expected"]["signals"]
    assert "http_post_ok" in v.signals or "thanks_url" in v.signals                        # never UI-only


@pytest.mark.parametrize("path", REPLAYS, ids=[os.path.basename(p)[:-5] for p in REPLAYS])
def test_recorded_runs_without_their_lead_post_would_not_confirm_on_ui_alone(path):
    fx, obs = load_replay(path)
    ui = Observation(**{**obs.__dict__, "calls": []})
    v = evaluate(ui)
    if "thanks_url" in fx["expected"]["signals"]:
        assert v.status == "CONFIRMED"           # a thank-you URL is a non-UI signal by itself
    else:
        assert v.status == "SUBMITTED_UNCONFIRMED" and v.reason == "UI-only confirmation, no lead POST seen"


# ---------------- against the mock dealership: the settle window ----------------
def test_ui_only_thank_you_with_no_post_is_unconfirmed_end_to_end(mock):
    mock["mode"] = "ui_only"
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    assert res.status == "SUBMITTED_UNCONFIRMED" and res.reason == "UI-only confirmation, no lead POST seen" and mock["posts"] == 0
    assert {n for n, e in v["evidence"]["all_signals"].items() if e["fired"]} == set(v["signals"]) == {"thanks_text", "form_gone"}


def test_a_late_post_inside_the_settle_window_turns_it_into_confirmed(mock):
    mock["mode"] = "late_post"      # thank-you + form gone at once, the lead POST only 1 s later
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    assert res.status == "CONFIRMED" and mock["posts"] == 1 and "http_post_ok" in res.signals
    assert v["evidence"]["lead_post"]["status"] == 200                                              # top-level lead_post evidence
    assert v["evidence"]["all_signals"]["http_post_ok"]["first_seen_s"] > v["evidence"]["all_signals"]["thanks_text"]["first_seen_s"]


def test_lead_post_5xx_with_a_thank_you_page_is_not_confirmed_end_to_end(mock):
    mock["lead_status"] = 500
    res, d = mock["run"]()
    assert res.status == "SUBMITTED_UNCONFIRMED" and "http_post_ok" not in res.signals and res.reason == "UI-only confirmation, no lead POST seen"
    v = json.loads((d / "verdict.json").read_text())
    assert v["evidence"]["lead_post"]["status"] == 500 and "form POST returned 500" in v["caveats"]


def test_verdict_is_never_finalized_on_the_first_poll(mock):
    res, d = mock["run"]()
    r = json.loads((d / "result.json").read_text())
    assert res.status == "CONFIRMED" and r["stages"][-1]["detail"]["polls"] >= 4                  # settle window (1.5 s at 250 ms) was waited through


# ---------------- which POST is the lead POST: trackers that echo the form never count ----------------
PAGE = "https://www.dealer.example/inventory/new-2026-trax/"


def post(url, status=200, ct="application/json", rct="", rtype="xhr", snippet="", lead=True, values=4):
    return NetCall("POST", url, status, rtype, ct, 90, ["email"], lead, resp_content_type=rct, body_snippet=snippet, lead_values=values)


@pytest.mark.parametrize("call,why", [
    (post("https://collect-us-west-2.tealiumiq.com/acct/2/i.gif", ct="multipart/form-data; boundary=x", rct="image/gif"), "image/gif"),
    (post("https://www.dealer.example/api/lead", rct="image/png"), "image/png"),                       # first-party, but an image came back
    (post("https://www.dealer.example/api/lead", status=204), "204"),
    (post("https://www.dealer.example/api/lead", snippet="GIF89a\x01\x00"), "tiny image"),
    (post("https://www.dealer.example/api/lead", rtype="ping"), "ping"),
    (post("https://www.dealer.example/g/collect"), "collect"),                                         # first-party server-side tag
    (post("https://www.dealer.example/b/beacon"), "beacon"),
    (post("https://px.ads.example/pixel/123"), "pixel"),
    (post("https://www.dealer.example/api/ping"), "ping"),
    (post("https://www.dealer.example/lead/track.gif"), "track"),
    (post("https://www.dealer.example/lead/x.gif"), "gif"),
    (post("https://analytics.vendor.example/v1/e"), "analytics"),
])
def test_tracker_posts_are_recognised(call, why):
    r = tracker_reason(call)
    assert r and why in r
    assert classify_post(call, PAGE)[0] == "tracker"
    v = evaluate(Observation(calls=[call], url_before=PAGE, url_after=PAGE, new_lines=[THANKS], form_after=False))
    assert "http_post_ok" not in v.signals and v.status == "SUBMITTED_UNCONFIRMED"


@pytest.mark.parametrize("call,kind", [
    (post("https://www.dealer.example/api/lead/save/abc"), "lead"),                                   # first-party JSON
    (post("https://www.dealer.example/inventory/new-2026-trax/", ct="multipart/form-data; boundary=x"), "lead"),  # gform to the page itself
    (post("https://www.dealer.example/form/confirm.htm", ct="application/x-www-form-urlencoded"), "lead"),
    (post("https://dealer.example/x", ct="application/x-www-form-urlencoded"), "lead"),                   # same registrable domain
    (post("https://api.leadvendor.example/v2/submit", ct="application/json"), "lead"),                    # third-party, obvious lead API
    (post("https://forms.vendor.example/f/123", ct="multipart/form-data; boundary=x"), "lead"),
    (post("https://www.dealer.example/api/lead", ct="text/plain"), "other"),                            # not form-shaped
    (post("https://api.heap.example/h", ct="application/json"), "tracker"),                             # third-party beacon-style endpoint
    (post("https://api.vendor.example/v2/records", ct="application/json"), "lead"),                     # third-party, form-shaped: counts (Part B)
    (post("https://www.dealer.example/api/lead", lead=False), "other"),                                  # does not carry the lead
])
def test_lead_post_needs_form_shape_and_a_first_party_or_lead_api_destination(call, kind):
    assert classify_post(call, PAGE)[0] == kind


def test_json_body_sent_as_text_plain_is_still_form_shaped():
    c = post("https://www.dealer.example/api/lead", ct="text/plain;charset=UTF-8")
    c.req_shape = "json"
    assert classify_post(c, PAGE) == ("lead", "first-party json POST")


def test_site_of_handles_ips_and_two_level_suffixes():
    assert site_of("https://www.courtesychev.com/x") == "courtesychev.com" == site_of("https://collect.courtesychev.com/")
    assert site_of("https://shop.dealer.co.uk/") == "dealer.co.uk" and site_of("http://127.0.0.1:8000/") == "127.0.0.1"
    assert site_of("http://dealer.test/") == "dealer.test" and site_of("") == ""


def test_request_keys_only_for_form_shaped_bodies_and_printable():
    assert _shape_and_keys('{"Email": 1, "FirstName": 2}', "text/plain") == ("json", ["Email", "FirstName"])
    assert _shape_and_keys("a=1&b=2", "application/x-www-form-urlencoded") == ("urlencoded", ["a", "b"])
    assert _shape_and_keys('--x\r\nContent-Disposition: form-data; name="input_1"\r\n\r\nv\r\n--x--', "multipart/form-data; boundary=x") == ("multipart", ["input_1"])
    assert _shape_and_keys("\x0a\x8f\x03junk=token&03AFcWeA5" + "z" * 300 + "=", "application/x-protobuffer") == ("", [])   # captcha reload
    assert _shape_and_keys("a=1&b=2", "text/plain") == ("", [])
    shape, keys = _shape_and_keys('{"ok": 1, "' + "k" * 200 + '": 2, "bad\\u0001": 3}', "application/json")
    assert shape == "json" and keys == ["ok"]


def test_lead_post_evidence_names_the_form_post_even_when_it_failed_and_lists_what_was_not_counted():
    beacon = post("https://collect.tags.example/acct/i.gif", ct="multipart/form-data; boundary=x", rct="image/gif")
    form404 = post(PAGE, status=404, ct="multipart/form-data; boundary=x")
    v = evaluate(Observation(calls=[beacon, form404, beacon], url_before=PAGE, url_after="https://www.dealer.example/thank-you/",
                             new_lines=[THANKS], form_after=False))
    assert v.status == "CONFIRMED" and "http_post_ok" not in v.signals          # thanks_url + thanks_text + form_gone, unchanged rule
    assert v.evidence["lead_post"]["status"] == 404 and v.evidence["lead_post"]["url"] == PAGE
    assert v.evidence["not_counted_posts"] == [{"url": "https://collect.tags.example/acct/i.gif", "status": 200, "kind": "tracker",
                                                "why": "response is image/gif"}]
    assert v.caveats[0] == "form POST returned 404"


def test_a_good_lead_post_is_preferred_over_an_earlier_failed_one():
    v = evaluate(Observation(calls=[post("https://www.dealer.example/api/lead", status=500), post("https://www.dealer.example/api/lead")],
                             url_before=PAGE, url_after=PAGE, new_lines=[], form_after=False))
    assert v.status == "CONFIRMED" and v.evidence["lead_post"]["status"] == 200 and v.evidence["lead_post"]["counted"] is True
    assert "form POST returned 500" in v.caveats


def test_caveat_when_no_lead_post_and_the_page_moved_on():
    v = evaluate(Observation(url_before=PAGE, url_after="https://www.dealer.example/thank-you/", new_lines=[], form_after=False))
    assert v.status == "CONFIRMED" and v.caveats == ["lead POST not observed, page navigated away"]


def test_a_tracker_403_is_not_a_block():
    beacon = post("https://collect.tags.example/acct/i.gif", status=403, rct="image/gif")
    assert evaluate(Observation(calls=[beacon], url_before=PAGE, url_after=PAGE)).status != "BLOCKED"
    real = post("https://www.dealer.example/api/lead", status=403)
    assert evaluate(Observation(calls=[real], url_before=PAGE, url_after=PAGE)).status == "BLOCKED"


def test_caveats_never_change_the_verdict():
    for fx_path in REPLAYS:
        fx, obs = load_replay(fx_path)
        v = evaluate(obs)
        import leadbot.verify as vf
        orig = vf.caveats
        try:
            vf.caveats = lambda o: []
            assert (evaluate(obs).status, evaluate(obs).signals) == (v.status, v.signals)
        finally:
            vf.caveats = orig


# ---------------- against the mock dealership: a beacon echoing the form ----------------
def test_beacon_only_with_thank_you_text_is_unconfirmed_end_to_end(mock):
    mock["mode"] = "beacon_only"
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    assert mock["beacons"] == 1 and mock["posts"] == 0
    assert res.status == "SUBMITTED_UNCONFIRMED" and res.reason == "UI-only confirmation, no lead POST seen"
    assert "lead_post" not in v["evidence"] and v["evidence"]["not_counted_posts"][0]["kind"] == "tracker"
    assert "lead POST not observed" in v["caveats"]
    net = json.loads((d / "submit_network.json").read_text())["calls"]
    gif = next(c for c in net if "/collect/" in c["url"])
    assert gif["carries_lead"] and gif["resp_content_type"] == "image/gif" and gif["body_snippet"] == ""   # recognised at capture, body never read


def test_courtesy_shape_end_to_end_confirmed_by_thank_you_url_with_the_404_as_a_caveat(mock):
    mock["mode"] = "courtesy"
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    assert mock["beacons"] == 1 and mock["posts"] == 1
    assert res.status == "CONFIRMED" and "http_post_ok" not in res.signals and "thanks_url" in res.signals
    assert v["evidence"]["lead_post"]["status"] == 404 and "/new/" in v["evidence"]["lead_post"]["url"]
    assert "form POST returned 404" in v["caveats"]
    assert result_json(d)["verdict"]["caveats"] == v["caveats"]


def test_verdict_json_always_has_a_caveats_list(mock):
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    assert res.status == "CONFIRMED" and v["caveats"] == []
