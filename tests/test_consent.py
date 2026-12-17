"""Consent banners that cover the form (leadbot.consent): fixture pages served through context.route, nothing touches the network."""
import ast
import inspect
import json
from contextlib import contextmanager
from urllib.parse import urlparse

import pytest
from playwright.sync_api import sync_playwright

from leadbot import consent, pipeline, submit
from leadbot.consent import pick_control
from test_live import HOME_HTML, INV_HTML, VIN

HOME = "http://dealer.test/"
SELECT = '<label>Language: <select name="ca-localization-tag" id="ca-localization-select-banner-primary"><option>English</option><option>Espa\u00f1ol</option></select></label> <a href="#privacy" data-k="policy">Privacy Policy</a> '
BTN = {"deny": '<button data-k="deny">Deny marketing cookies</button>', "allow": '<button data-k="allow">Allow all cookies</button>',
       "custom": '<button data-k="custom">Customize cookie settings</button>', "accept": '<button data-k="accept">Accept all</button>',
       "close": '<button data-k="close" aria-label="Close">&times;</button>'}


def vdp(st):
    buttons = "".join(BTN[b] for b in st["buttons"])
    extra = SELECT if st.get("select") else ""
    footer = ('<footer id="lf" style="border-top:1px solid #999">We use cookies and tracking. <input type="email" name="newsletterEmail" placeholder="Email"></footer>'
              if st.get("form_panel") else "")
    return f"""<html><title>2026 Chevrolet Trax</title><body><h1>2026 Chevrolet Trax Activ</h1><p>$24,990</p><p>VIN {VIN}</p>
<button id="open">Check Availability</button>
<div id="m" style="display:none;position:fixed;inset:40px;background:#fff;z-index:50"><form id="f"><h3>Check Availability for 2026 Chevrolet Trax</h3>
 <input style="display:block;height:30px;margin:4px" name="firstName"><input style="display:block;height:30px;margin:4px" name="lastName">
 <input style="display:block;height:30px;margin:4px" type="email" name="email"><input style="display:block;height:30px;margin:4px" type="tel" name="phone">
 <button type="submit">Check Availability</button></form><div id="msg"></div></div>
<div id="cb" style="display:none;position:fixed;left:0;right:0;bottom:0;background:#fff;z-index:9999;padding:8px;border-top:2px solid #000">
 <p>Your Privacy &amp; Cookies. We use cookies and tracking technologies to improve your experience.</p>{extra}{buttons}{footer}</div>
<script>
const S = {{when: '{st["when"]}', denyCloses: {str(st["deny_closes"]).lower()}, noReopen: {str(st["no_reopen"]).lower()}}};
const m = document.getElementById('m'), cb = document.getElementById('cb'), f = document.getElementById('f'), msg = document.getElementById('msg');
const log = c => fetch('/log?c=' + c);
function place() {{ if (!document.getElementById('cb')) return; cb.style.top = (f.querySelector('button').getBoundingClientRect().top - 8) + 'px'; cb.style.bottom = '0'; cb.style.display = 'block'; }}
document.getElementById('open').onclick = () => {{ m.style.display = 'block'; if (S.when === 'start') place(); }};
f.addEventListener('input', () => {{ if (S.when === 'late' && document.getElementById('cb') && cb.style.display === 'none') place(); }});
cb.querySelectorAll('button').forEach(b => b.onclick = () => {{ log(b.dataset.k);
  if (b.dataset.k === 'deny' || b.dataset.k === 'close') {{ cb.remove(); if (S.denyCloses) {{ f.reset(); m.style.display = 'none'; if (S.noReopen) document.getElementById('open').remove(); }} }} }});
f.onsubmit = async e => {{ e.preventDefault();
  await fetch('/api/lead', {{method: 'POST', headers: {{'content-type': 'application/json'}}, body: JSON.stringify(Object.fromEntries(new FormData(f)))}});
  msg.textContent = "Thank you! We'll be in touch shortly."; f.style.display = 'none'; }};
</script></body></html>"""


@pytest.fixture
def site(tmp_path, monkeypatch):
    st = {"select": False, "form_panel": False, "buttons": ["custom", "deny", "allow"], "when": "late", "deny_closes": False, "no_reopen": False,
          "clicks": [], "posts": 0, "ledger": tmp_path / "submitted.json"}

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
            page = vdp(st)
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
    st["run"] = lambda: pipeline.run(HOME, True, False, None, tmp_path / "runs", ledger_path=st["ledger"],
                                     verify_budget_s=20) + (None,)
    return st


def go(site):
    res, d, _ = site["run"]()
    return res, json.loads((d / "result.json").read_text()), d


# ---------------- end to end ----------------
def test_late_sticky_banner_over_the_button_deny_is_clicked_not_customize_or_allow(site):
    res, r, d = go(site)
    assert site["clicks"] == ["deny"] and site["posts"] == 1 and res.status == "CONFIRMED"
    b = r["banner_dismissed"]
    assert len(b) == 1 and b[0]["control"] == "Deny marketing cookies" and b[0]["rank"] == "deny"
    assert b[0]["when"] == "submit" and b[0]["appeared"] == "after_form_open" and "cb" in b[0]["container"] and "fixed" in b[0]["container"]
    assert b[0]["seen"] == ["Customize cookie settings", "Deny marketing cookies", "Allow all cookies"] and b[0]["form_restored"] == "intact"
    assert isinstance(b[0]["at_s"], float) and r["banner_not_dismissed"] == []


def test_banner_with_a_language_select_and_privacy_link_like_the_real_one_deny_is_clicked(site):
    """Mirrors the structure that defeated the first Naperville attempt: fixed, full width, cookie wording, a language <select>,
    a Privacy Policy link, and Customize / Deny / Allow all buttons."""
    site["select"] = True
    site["buttons"] = ["custom", "allow", "deny"]
    res, r, _ = go(site)
    b = r["banner_dismissed"]
    assert site["clicks"] == ["deny"] and res.status == "CONFIRMED" and b[0]["control"] == "Deny marketing cookies"
    assert "Privacy Policy" in b[0]["seen"] and "policy" not in site["clicks"]          # the link was seen, never clicked


def test_fixed_lead_form_panel_with_cookie_wording_and_an_email_input_is_not_a_banner(site):
    site["form_panel"] = True       # cookie words + Deny button + a visible email input inside the fixed container
    res, r, _ = go(site)
    assert site["clicks"] == [] and r["banner_dismissed"] == [] and r["banner_not_dismissed"] == []   # not recognised: nothing clicked, nothing logged
    assert res.status == "FAILED_SUBMIT" and res.reason == "SUBMIT_NOT_CLICKABLE" and site["posts"] == 0


def test_banner_present_when_the_form_opens_is_dismissed_before_filling(site):
    site["when"] = "start"
    res, r, _ = go(site)
    b = r["banner_dismissed"]
    assert site["clicks"] == ["deny"] and res.status == "CONFIRMED" and b[0]["when"] == "pre-fill" and b[0]["appeared"] == "before_or_at_form_open"


def test_only_accept_and_customize_nothing_is_clicked_and_submit_fails_not_clickable(site):
    site["buttons"] = ["accept", "custom"]
    res, r, d = go(site)
    assert res.status == "FAILED_SUBMIT" and res.reason == "SUBMIT_NOT_CLICKABLE"
    assert site["clicks"] == [] and site["posts"] == 0 and not site["ledger"].exists()   # nothing clicked, nothing sent, no ledger entry
    nd = r["banner_not_dismissed"]
    assert nd and nd[0]["seen"] == ["Accept all", "Customize cookie settings"] and nd[0]["dismissed"] is False
    assert r["stages"][-1]["detail"]["consent_banner"]["seen"] == ["Accept all", "Customize cookie settings"]


def test_close_x_is_used_when_there_is_no_deny_control(site):
    site["buttons"] = ["custom", "allow", "close"]
    res, r, _ = go(site)
    assert site["clicks"] == ["close"] and res.status == "CONFIRMED" and r["banner_dismissed"][0]["rank"] == "close"


@pytest.mark.parametrize("when", ["start", "late"])
def test_dismissal_that_closes_the_modal_and_loses_values_reopens_and_refills_once(site, when):
    site["when"], site["deny_closes"] = when, True
    res, r, _ = go(site)
    b = r["banner_dismissed"][0]
    assert res.status == "CONFIRMED" and site["posts"] == 1 and site["clicks"] == ["deny"]
    assert b["form_restored"] in ("reopened+refilled", "reopened-before-fill")
    assert all(x["ok"] for x in r["stages"][3]["detail"]["filled"])


def test_if_the_form_cannot_be_reopened_submit_is_never_clicked(site):
    site["when"], site["deny_closes"], site["no_reopen"] = "late", True, True
    res, r, _ = go(site)
    assert res.status == "FAILED_SUBMIT" and res.reason.startswith("FORM_LOST_AFTER_BANNER") and site["posts"] == 0
    assert not site["ledger"].exists()


def test_no_banner_at_all_nothing_changes(site):
    site["buttons"] = []
    site["when"] = "never"
    res, r, _ = go(site)
    assert res.status == "CONFIRMED" and site["clicks"] == [] and r["banner_dismissed"] == [] and r["banner_not_dismissed"] == []


# ---------------- pure picker ----------------
def c(text="", aria="", nav=False, n=0):
    return {"n": n, "text": text, "aria": aria, "navigates": nav}


def test_pick_control_order_and_exclusions():
    allc = [c("Customize cookie settings"), c("Allow all cookies"), c("Close", n=2), c("Reject all", n=3)]
    assert pick_control(allc)[0]["text"] == "Reject all" and pick_control(allc)[1] == "deny"      # deny beats close
    assert pick_control([c("Accept all"), c("Manage preferences"), c("Settings")]) is None
    assert pick_control([c("Allow all"), c("Close")])[1] == "close"
    assert pick_control([c("I agree"), c("Agree and close")]) is None
    assert pick_control([c("Disagree")])[1] == "deny"                                              # 'disagree' is not 'agree'
    assert pick_control([c("Necessary cookies only")])[1] == "deny" and pick_control([c("Only essential")])[1] == "deny"
    assert pick_control([c("Decline and manage settings")]) is None
    assert pick_control([c("Reject all", nav=True)]) is None                                       # leaves the URL: never clicked
    assert pick_control([c("", aria="Close")])[1] == "close" and pick_control([c("×")])[1] == "close"


# ---------------- the banner click is not the submit click ----------------
def _clicks(mod):
    tree = ast.parse(inspect.getsource(mod))
    return tree, [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("click", "dblclick", "tap")]


def test_banner_click_is_a_separate_code_path_from_the_one_submit_click():
    tree, cs = _clicks(submit)
    assert len(cs) == 1                                                                           # submit.py: still exactly one click
    ctree, ccs = _clicks(consent)
    assert len(ccs) == 1
    fn = next(n for n in ast.walk(ctree) if isinstance(n, ast.FunctionDef) and n.name == "_click_banner_control")
    assert ccs[0] in list(ast.walk(fn))                                                           # the banner click lives in its own function
    assert "_click_banner_control" not in inspect.getsource(submit)                               # and submit never calls it directly
