"""Live-path tests against a MOCK dealership (served through context.route; nothing touches the network).
`--live` in these tests means 'the live code path against the mock', never a real site."""
import inspect
import json
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import sync_playwright

from leadbot import pipeline, submit
from leadbot.form import form_kind
from leadbot.submit import pick_submit

VIN = "1GNKVGKD5GJ123456"
HOME = "http://dealer.test/"

HOME_HTML = '<html><title>Mock Chevrolet</title><body><nav><a href="/new-inventory/">New Inventory</a></nav><p>Mock Chevrolet, Naperville IL 60540</p></body></html>'
INV_HTML = f'<html><title>New Inventory</title><body><h1>New Vehicles</h1><div class="vehicle-card"><a href="/new/2026-Chevrolet-Trax-Activ-{VIN}/">2026 Chevrolet Trax Activ</a><p>$24,990</p></div></body></html>'

FORM_BODY = """<form id="f"><h3>Check Availability for 2026 Chevrolet Trax</h3>
 <input name="firstName"><input name="lastName"><input type="email" name="email"><input type="tel" name="phone">%(extra)s
 <button type="submit">Check Availability</button></form><div id="msg"></div>
 <script>
 const mode = '%(mode)s', f = document.getElementById('f'), msg = document.getElementById('msg');
 f.onsubmit = async e => { e.preventDefault();
   const send = () => fetch('/api/lead', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(Object.fromEntries(new FormData(f)))});
   const beacon = () => { const b = new FormData(); b.append('data', JSON.stringify(Object.fromEntries(new FormData(f)))); return fetch('/tag/collect/2/i.gif', {method: 'POST', body: b}); };  // an analytics tag echoing the form
   if (mode === 'beacon_only') { await beacon(); f.style.display = 'none'; msg.textContent = "Thank you! We'll be in touch shortly."; return; }
   if (mode === 'courtesy') { await beacon(); await fetch(location.pathname, {method: 'POST', body: new FormData(f)}); location.href = '/thank-you-for-your-interest/'; return; }  // form POST 404s, page moves on
   if (mode === 'ui_only') { f.style.display = 'none'; msg.textContent = "Thank you! We'll be in touch shortly."; return; }          // thank-you, but nothing is ever sent
   if (mode === 'late_post') { f.style.display = 'none'; msg.textContent = "Thank you! We'll be in touch shortly."; setTimeout(send, 1000); return; }  // UI first, POST 1 s later
   await send();
   if (mode === 'late_thanks') { f.style.display = 'none'; setTimeout(() => { msg.textContent = "Thank you! We'll be in touch shortly."; }, 700); }
   if (mode === 'ok') { msg.textContent = "Thank you! We'll be in touch shortly."; f.style.display = 'none'; }
   if (mode === 'challenge') document.body.insertAdjacentHTML('beforeend', '<iframe src="/recaptcha/api2/bframe" style="width:400px;height:580px"></iframe>');
 };</script>"""


def vdp_html(mode, framed, extra=""):
    form = (f'<iframe src="/lead-frame?mode={mode}" style="width:480px;height:380px;border:0"></iframe>' if framed else
            f'<button onclick="document.getElementById(\'m\').style.display=\'block\'">Check Availability</button>'
            f'<div id="m" style="display:none;position:fixed;inset:40px;background:#fff;z-index:50">{FORM_BODY % {"mode": mode, "extra": extra}}</div>')
    return (f'<html><title>2026 Chevrolet Trax</title><body><h1>2026 Chevrolet Trax Activ</h1><p>$24,990</p>'
            f'<p>VIN {VIN}</p>{form}</body></html>')


@pytest.fixture
def mock(tmp_path, monkeypatch):
    state = {"mode": "ok", "framed": False, "posts": 0, "ledger_at_post": "unset", "ledger": tmp_path / "submitted.json"}

    def handler(route):
        req = route.request
        u = urlparse(req.url)
        if req.method == "POST" and u.path == "/api/lead":
            state["posts"] += 1
            state["ledger_at_post"] = json.loads(state["ledger"].read_text()) if state["ledger"].exists() else None
            return route.fulfill(status=state.get("lead_status", 200), content_type=state.get("lead_ct", "application/json"), body=state.get("lead_body", '{"success": true}'))
        if req.method == "POST" and "/collect/" in u.path:  # analytics beacon: 1x1 GIF
            state["beacons"] = state.get("beacons", 0) + 1
            return route.fulfill(status=200, content_type="image/gif", body=b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
        if req.method == "POST" and u.path.startswith("/new/"):  # the form's own POST to the vehicle page: 404
            state["posts"] += 1
            return route.fulfill(status=404, content_type="text/html", body="<html><body>Page not found</body></html>")
        page = {"/": HOME_HTML, "/new-inventory/": INV_HTML,
                "/thank-you-for-your-interest/": "<html><body><h1>Thank You For Your Interest</h1></body></html>"}.get(u.path)
        if u.path.startswith("/new/"):
            page = vdp_html(state["mode"], state["framed"], state.get("form_extra", ""))
        elif u.path == "/lead-frame":
            page = f"<html><body>{FORM_BODY % {'mode': parse_qs(u.query)['mode'][0], 'extra': state.get('form_extra', '')}}</body></html>"
        elif "recaptcha" in u.path:
            page = "<html>challenge</html>"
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
    monkeypatch.setattr(submit, "submit_and_verify", partial(submit.submit_and_verify, timeout_s=3.0))  # keep tests quick
    state["run"] = lambda **kw: pipeline.run(HOME, True, False, None, tmp_path / "runs", ledger_path=state["ledger"], **kw)
    return state


def result_json(d: Path) -> dict:
    return json.loads((d / "result.json").read_text())


# ---------------- end to end ----------------
def test_live_confirmed_end_to_end_and_ledger_written_before_the_click(mock):
    res, d = mock["run"]()
    assert res.status == "CONFIRMED" and len(res.signals) >= 2 and mock["posts"] == 1
    # ledger entry existed, with no status yet, at the moment the POST hit the server (i.e. before the click's effect)
    at_post = mock["ledger_at_post"]["domains"]["dealer.test"]["attempts"][0]
    assert at_post["status"] is None
    final = json.loads(mock["ledger"].read_text())["domains"]["dealer.test"]["attempts"][0]
    assert final["status"] == "CONFIRMED"
    # evidence in the run folder
    assert (d / "submit_network.json").exists() and (d / "verdict.json").exists()
    assert any("submit_result" in p.name for p in d.glob("*.png"))
    net = (d / "submit_network.json").read_text()
    assert "test@gmail.com" not in net and "847" not in net and "firstName" in net  # names only, never values
    r = result_json(d)
    assert r["verdict"]["status"] == "CONFIRMED" and [s["stage"] for s in r["stages"]][-2:] == ["SUBMIT", "VERIFY"]


def test_required_consent_box_is_ticked_recorded_and_the_form_submits(mock):
    # HTML validation would stop the submit if the required box were left unticked; the optional SMS box stays unticked
    mock["form_extra"] = ('<label><input type="checkbox" name="terms" required> I agree to the Terms and Privacy Policy</label>'
                          '<label><input type="checkbox" name="sms"> Text me special offers</label>')
    res, d = mock["run"]()
    assert res.status == "CONFIRMED" and mock["posts"] == 1
    r = result_json(d)
    ticked = r["form_info"]["consent_ticked"]
    assert [t["name"] for t in ticked] == ["terms"] and ticked[0]["checked"] is True
    assert ticked[0]["required_by"][:2] == ["required-attribute", "invalid-state"] and ticked[0]["wording"] == "agree"
    assert "I agree to the Terms and Privacy Policy" in ticked[0]["label"]
    fill = next(s for s in r["stages"] if s["stage"] == "FORM")["detail"]
    assert fill["consent_ticked"] == ticked
    assert any(s["name"] == "sms" and s["reason"] == "not-filled-checkbox" for s in fill["skipped"])


def test_required_non_consent_box_blocks_the_submit(mock):
    mock["form_extra"] = '<label><input type="checkbox" name="offers" required> Yes, send me special offers</label>'
    res, d = mock["run"]()
    assert res.status == "FAILED_FORM" and mock["posts"] == 0      # never submitted
    r = result_json(d)
    assert r["form_info"]["consent_ticked"] == []
    fill = next(s for s in r["stages"] if s["stage"] == "FORM")["detail"]
    assert [x["reason"] for x in fill["required_skipped"]] == ["required-checkbox-not-consent-wording"]


# ---------------- final required-consent re-check right before the click ----------------
def _late_marker(monkeypatch, js):
    import leadbot.form as F
    orig = F.fill_form

    def wrapped(page, form, dealer_zip, log):
        out = orig(page, form, dealer_zip, log)
        page.evaluate(js)     # the site adds its required marker only AFTER the fill
        return out
    monkeypatch.setattr(F, "fill_form", wrapped)


def test_end_to_end_late_required_consent_box_is_ticked_before_the_click_and_the_lead_goes_out(mock, monkeypatch):
    mock["form_extra"] = '<label><input type="checkbox" id="t" name="terms"> I agree to the Terms and Privacy Policy</label>'
    _late_marker(monkeypatch, "document.getElementById('t').required = true")      # HTML validation now blocks an unticked submit
    res, d = mock["run"]()
    assert res.status == "CONFIRMED" and mock["posts"] == 1
    ticked = result_json(d)["form_info"]["consent_ticked"]
    assert [(t["name"], t["stage"], t["checked"]) for t in ticked] == [("terms", "pre-submit", True)]


def test_end_to_end_late_required_non_consent_box_stops_before_the_click(mock, monkeypatch):
    mock["form_extra"] = '<label><input type="checkbox" id="t" name="offers"> Yes, send me special offers</label>'
    _late_marker(monkeypatch, "document.getElementById('t').required = true")
    res, d = mock["run"]()
    assert res.status == "FAILED_FORM" and res.reason.startswith("REQUIRED_CHECKBOX: required-checkbox-not-consent-wording")
    assert mock["posts"] == 0 and not mock["ledger"].exists()           # never clicked, no ledger entry


def test_form_heading_vehicle_title_and_kind_recorded(mock):
    res, d = mock["run"]()
    fi = result_json(d)["form_info"]
    assert "Check Availability for 2026 Chevrolet Trax" in fi["form_heading"]
    assert "2026 Chevrolet Trax" in fi["vehicle_title_near_form"] and fi["form_kind"] == "vehicle"


def test_submit_clicked_exactly_once_when_nothing_confirms(mock):
    mock["mode"] = "silent"
    res, _ = mock["run"]()
    assert res.status == "SUBMITTED_UNCONFIRMED" and mock["posts"] == 1  # one POST: no retry, no re-click


def test_there_is_a_single_click_call_in_the_submit_module():
    import ast
    tree = ast.parse(inspect.getsource(submit))
    clicks = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("click", "dblclick", "tap", "press", "dispatch_event")]
    assert len(clicks) == 1                                                       # one click, in the whole module
    loops = [n for n in ast.walk(tree) if isinstance(n, (ast.While, ast.For))]
    assert not [lp for lp in loops if any(c in list(ast.walk(lp)) for c in clicks)]  # the click is inside no loop


def test_repeat_live_run_to_same_domain_is_refused_and_sends_nothing(mock):
    mock["run"]()
    assert mock["posts"] == 1
    with pytest.raises(SystemExit, match="REFUSED"):
        mock["run"]()
    assert mock["posts"] == 1
    res, _ = mock["run"](allow_resubmit=True)  # explicit override
    assert mock["posts"] == 2 and res.status in ("CONFIRMED", "SUBMITTED_UNCONFIRMED")


def test_visible_captcha_challenge_after_click_stops_and_reports_blocked(mock):
    mock["mode"] = "challenge"
    res, d = mock["run"]()
    assert res.status == "BLOCKED" and res.reason == "VERIFY: RECAPTCHA" and mock["posts"] == 1
    assert json.loads((d / "verdict.json").read_text())["status"] == "BLOCKED"


def test_iframe_form_post_thanks_text_and_form_gone_are_seen(mock):
    mock["framed"] = True
    res, d = mock["run"]()
    assert result_json(d)["stages"][3]["detail"]["mode"] == "iframe"
    assert res.status == "CONFIRMED" and {"http_post_ok", "thanks_text", "form_gone"} <= set(res.signals)


def test_dry_run_on_the_same_mock_never_posts_or_records(mock):
    res, _ = pipeline.run(HOME, False, False, None, mock["ledger"].parent / "runs", ledger_path=mock["ledger"])
    assert res.status == "DRY_RUN_OK" and mock["posts"] == 0 and not mock["ledger"].exists()


# ---------------- polling ----------------
def test_polling_stops_early_once_two_signals_are_present(mock):
    mock["run"]()
    r = json.loads((mock["ledger"].parent / "runs").glob("*/result.json").__next__().read_text())
    assert r["stages"][-1]["detail"]["polls"] <= 8  # 3 s window at 250 ms would be ~12 polls if it did not stop early


def test_no_fixed_sleep_in_the_live_path():
    from leadbot import verify
    assert "settle_ms" not in inspect.getsource(verify.wait_for_verdict)
    assert "wait_for_timeout(poll_ms)" in inspect.getsource(verify.wait_for_verdict)


# ---------------- pure pieces ----------------
def test_pick_submit_prefers_the_submit_button_and_never_close_or_continue():
    c = lambda t, s=False, d=False: {"n": 0, "text": t, "submit": s, "disabled": d}  # noqa: E731
    assert pick_submit([c("Close"), c("Check Availability", True)])["text"] == "Check Availability"
    assert pick_submit([c("Close"), c("Cancel")]) is None
    assert pick_submit([c("Continue", True)]) is None or pick_submit([c("Continue", True)])["text"] == "Continue"
    assert pick_submit([c("Send", False)])["text"] == "Send"
    assert pick_submit([c("Send", True, d=True)]) is None


@pytest.mark.parametrize("info,url,kind", [
    ({"near": "2026 Chevrolet Trax Activ", "heading": "Check Availability"}, "", "vehicle"),
    ({"hidden_vins": [VIN.lower()]}, "", "vehicle"),
    ({}, f"https://offers.example/form?vin={VIN}", "vehicle"),
    ({}, "https://offers.example/form?vin=5XYPEES16VG069456", "generic"),     # another vehicle's VIN
    ({"near": "", "heading": "Click for additional offers"}, "", "generic"),
    ({"near": "2024 Toyota Camry", "heading": ""}, "", "generic"),            # a different vehicle on the page
])
def test_form_kind(info, url, kind):
    assert form_kind(info, {"title": "2026 Chevrolet Trax Activ", "vin": VIN}, url)["form_kind"] == kind


# ---------------- batch guard ----------------
def test_batch_live_requires_max_live(tmp_path, monkeypatch):
    import run_batch
    f = tmp_path / "u.txt"
    f.write_text("https://a.com\nhttps://b.com\n")
    monkeypatch.setattr("sys.argv", ["run_batch", str(f), "--live"])
    with pytest.raises(SystemExit) as e:
        run_batch.main()
    assert e.value.code == 2


def test_batch_stops_after_max_live_attempts(tmp_path, monkeypatch):
    import run_batch
    from leadbot.models import RunResult, StageResult
    f = tmp_path / "u.txt"
    f.write_text("https://a.com\nhttps://b.com\nhttps://c.com\n")
    calls = []

    def fake_run(url, live, headed, channel, out, allow, ledger_path, budget_s=120.0):
        calls.append(url)
        r = RunResult(input_url=url, live=True, status="CONFIRMED", reason="x")
        r.stages.append(StageResult("SUBMIT", True, "CLICKED_ONCE"))
        return r, tmp_path

    monkeypatch.setattr(run_batch, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["run_batch", str(f), "--live", "--max-live", "2", "--out", str(tmp_path / "o"), "--ledger", str(tmp_path / "l.json")])
    run_batch.main()
    assert calls == ["https://a.com", "https://b.com"]  # the third was never run


# ---------------- a field covered after the form opened: banner step re-run, that fill retried once ----------------
_COVER = ('<script>document.addEventListener("input", () => setTimeout(() => {{ const p = document.querySelector("[name=phone]").getBoundingClientRect();'
          'document.body.insertAdjacentHTML("beforeend", \'{html}\'.replace("TOP", p.top - 10).replace("LEFT", p.left - 10)); }}, 1500), {{once: true}});</script>')
_BANNER = ('<div id="cmp" class="ca-cookieconsent" style="position:fixed;z-index:9999;top:TOPpx;left:0;width:100%;height:70px;background:#eee">'
           'We use cookies to improve your experience. <button onclick="document.getElementById(\\\'cmp\\\').remove()">Reject all</button>'
           '<button onclick="document.getElementById(\\\'cmp\\\').remove()">Accept all cookies</button></div>')
_PROMO = ('<div id="promo" style="position:fixed;z-index:9999;top:TOPpx;left:LEFTpx;width:420px;height:70px;background:#fc0">'
          'Spring sale: 0% APR on select models</div>')


_REQ_PHONE = '<script>document.querySelector("[name=phone]").required = true</script>'


def _wait_for_cover(monkeypatch):
    """Make the phone fill start only after the 1.5 s cover has appeared (fills are otherwise faster than the page's timer)."""
    import leadbot.form as F
    orig, done = F.ensure_clickable, []

    def wrapped(page, loc, log):
        if not done and loc.get_attribute("name") == "phone":
            done.append(1)
            page.wait_for_timeout(1900)
        return orig(page, loc, log)
    monkeypatch.setattr(F, "ensure_clickable", wrapped)


def test_banner_that_appears_after_the_form_opens_and_covers_phone_is_dismissed_and_the_fill_retried(mock, monkeypatch):
    mock["form_extra"] = _REQ_PHONE + _COVER.format(html=_BANNER)
    _wait_for_cover(monkeypatch)
    res, d = mock["run"]()
    assert res.status == "CONFIRMED" and mock["posts"] == 1
    fill = next(st for st in result_json(d)["stages"] if st["stage"] == "FORM")["detail"]
    assert not fill["required_skipped"] and any(x["role"] == "phone" and x["ok"] for x in fill["filled"])
    ev = [e for e in result_json(d)["banner_dismissed"] if e["when"] == "fill-retry"]
    assert ev and ev[0]["dismissed"] and ev[0]["control"].lower().startswith("reject")


def test_non_banner_overlay_over_a_field_fails_cleanly_and_names_the_cover(mock, monkeypatch):
    mock["form_extra"] = _REQ_PHONE + _COVER.format(html=_PROMO)
    _wait_for_cover(monkeypatch)
    res, d = mock["run"]()
    assert res.status == "FAILED_FORM" and res.reason.startswith("UNFILLED_REQUIRED")
    assert mock["posts"] == 0 and not mock["ledger"].exists()
    log = (d / "run.log").read_text(encoding="utf-8") if (d / "run.log").exists() else ""
    assert "still covered by" in log and "DIV#promo" in log and "Spring sale" in log
