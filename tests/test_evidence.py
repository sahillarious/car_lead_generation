"""Evidence-only additions: where/what the thank-you text was, and the lead POST's response body.
None of this changes a verdict (tests below assert that)."""
import json
import time

import pytest

from leadbot.verify import (MAX_BODY_BYTES, NetCall, Observation, all_signals_evidence, analyze_body, evaluate, sanitize_snippet)
from test_hang import dealer, run_cli  # noqa: F401 - fixtures/helpers for the real-process test
from test_live import mock, result_json  # noqa: F401

THANKS = "Thank You! An Experienced Internet Manager Will Contact You Shortly"


def lead_call(**kw):
    return NetCall("POST", "https://d.example/api/lead/save/abc?token=1", 200, "xhr", "application/json", 90, ["Email"], True, **kw)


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


# ---------------- every signal is always recorded (evidence only) ----------------
def test_all_signals_helper_marks_decision_time_vs_settle_time_and_never_touches_the_verdict():
    early = Observation(calls=[lead_call()], new_lines=[], form_after=False)                      # decided on http_post_ok + form_gone
    later = Observation(calls=[lead_call()], new_lines=[THANKS], line_where={THANKS: "modal"}, form_after=False,
                        url_before="https://d.example/v", url_after="https://d.example/thank-you/")
    v = evaluate(early)
    sig = all_signals_evidence(v.signals, [early, later])
    assert v.status == "CONFIRMED" and v.signals == ["http_post_ok", "form_gone"]                    # unchanged by the later look
    assert [sig[n]["at"] for n in ("http_post_ok", "form_gone", "thanks_text", "thanks_url")] == ["decision", "decision", "settle", "settle"]
    assert sig["thanks_text"]["phrase"] == "Thank You" and sig["thanks_text"]["where"] == "modal" and sig["thanks_url"]["url_after"].endswith("/thank-you/")
    assert sig["http_post_ok"]["post"]["status"] == 200
    none = all_signals_evidence([], [Observation()])
    assert all(none[n] == {"fired": False, "at": None} for n in none) and set(none) == {"http_post_ok", "thanks_text", "thanks_url", "form_gone"}


def test_late_signal_is_recorded_after_an_early_verdict_without_changing_it(mock):
    mock["mode"] = "late_thanks"     # POST ok + form hidden at once -> CONFIRMED; the thank-you text only renders 700 ms later
    res, d = mock["run"]()
    v = json.loads((d / "verdict.json").read_text())
    sig = v["evidence"]["all_signals"]
    assert res.status == "CONFIRMED" and res.signals == ["http_post_ok", "form_gone"] == v["signals"]   # the decision rule did not move
    assert sig["thanks_text"]["fired"] and sig["thanks_text"]["at"] == "settle" and sig["thanks_text"]["where"] == "modal"
    assert sig["thanks_url"] == {"fired": False, "at": None}
    assert sig["http_post_ok"]["at"] == sig["form_gone"]["at"] == "decision"


def test_every_verdict_json_lists_all_four_signals(mock):
    res, d = mock["run"]()
    assert set(json.loads((d / "verdict.json").read_text())["evidence"]["all_signals"]) == {"http_post_ok", "thanks_text", "thanks_url", "form_gone"}
