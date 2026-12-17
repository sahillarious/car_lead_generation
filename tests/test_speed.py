"""Speed (step 2): condition waits instead of fixed sleeps, a fast 'did this click navigate?' check, the consent pre-check,
parallel dry batches (live stays strictly sequential), per-step timings and de-duplicated urls_visited."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from leadbot import browser, form, vehicle
from leadbot.browser import _click_nav, dismiss_consent, settle
from test_live import mock, result_json  # noqa: F401


# ---------------- settle: returns on a quiet page, never later than the old 4 s ----------------
class FakePage:
    """evaluate() returns the next signature (the last one repeats); waits really wait."""

    def __init__(self, sigs):
        self.sigs = list(sigs)

    def evaluate(self, js, *a):
        return self.sigs.pop(0) if len(self.sigs) > 1 else self.sigs[0]

    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000)


def test_settle_returns_soon_once_the_loaded_page_is_quiet():
    t0 = time.time()
    assert settle(FakePage(["complete:300:40:5"])) == "quiet"
    assert time.time() - t0 < 1.2


def test_settle_is_capped_and_ignores_nothing_that_still_changes():
    n = iter(range(10_000))
    page = FakePage([])
    page.evaluate = lambda js, *a: f"interactive:{next(n)}:40:5"   # links keep arriving
    t0 = time.time()
    assert settle(page, max_s=1.0) == "max" and 0.95 <= time.time() - t0 < 1.5
    assert browser.SETTLE_MAX_S <= 4.0                                   # never longer than the old networkidle cap


def test_settle_before_the_load_event_needs_a_long_quiet_window(monkeypatch):
    assert browser.SETTLE_QUIET_EARLY_S > browser.SETTLE_QUIET_S
    monkeypatch.setattr(browser, "SETTLE_QUIET_EARLY_S", 0.5)
    assert settle(FakePage(["interactive:300:40:5"])) == "quiet-early"


def test_settle_signature_ignores_tracking_iframes_and_body_children():
    assert "iframe" not in browser._DOM_SIG_JS and "childElementCount" not in browser._DOM_SIG_JS


# ---------------- after a trigger click: poll for the form, but give its scripts 2 s ----------------
def _cand(name="email"):
    return {"frame": SimpleNamespace(url="https://d.example/vdp"), "group": {"fields": [{"name": name, "id": "", "label": ""}]}}


def test_new_form_is_not_used_before_its_scripts_had_time(monkeypatch):
    monkeypatch.setattr(form, "scan_frames", lambda page: [_cand()])
    t0 = time.time()
    c = form._wait_new_form(FakePage(["x"]), set(), form.TRIGGER_WAIT_S)
    assert c is not None and form.TRIGGER_MIN_S - 0.05 <= time.time() - t0 < form.TRIGGER_MIN_S + 0.6


def test_a_form_that_appears_after_the_old_2s_point_is_still_found(monkeypatch):
    t0 = time.time()
    monkeypatch.setattr(form, "scan_frames", lambda page: [_cand()] if time.time() - t0 > 2.1 else [])
    c = form._wait_new_form(FakePage(["x"]), set(), form.TRIGGER_WAIT_S)
    assert c is not None and time.time() - t0 <= form.TRIGGER_WAIT_S + 0.5     # the old fixed 2 s + one scan missed it


def test_no_new_form_gives_up_at_the_deadline_and_an_errored_click_waits_less(monkeypatch):
    monkeypatch.setattr(form, "scan_frames", lambda page: [])
    t0 = time.time()
    assert form._wait_new_form(FakePage(["x"]), set(), form.TRIGGER_WAIT_S) is None
    assert form.TRIGGER_WAIT_S - 0.05 <= time.time() - t0 < form.TRIGGER_WAIT_S + 0.6
    monkeypatch.setattr(form, "scan_frames", lambda page: [_cand()])
    t1 = time.time()
    assert form._wait_new_form(FakePage(["x"]), set(), form.TRIGGER_WAIT_ERR_S) is not None
    assert time.time() - t1 < form.TRIGGER_WAIT_ERR_S + 0.6


def test_a_form_already_there_before_the_click_is_not_new(monkeypatch):
    monkeypatch.setattr(form, "scan_frames", lambda page: [_cand()])
    assert form._wait_new_form(FakePage(["x"]), {form._gkey(_cand())}, 0.5) is None


# ---------------- vdp scroll: waits for the link count to settle, not a fixed 1.8 s ----------------
def test_scroll_wait_returns_when_links_stop_changing():
    page = FakePage(["120"])
    t0 = time.time()
    vehicle._links_quiet(page)
    assert vehicle.SCROLL_QUIET_MS / 1000 - 0.05 <= time.time() - t0 < vehicle.SCROLL_STEP_MAX_MS / 1000 + 0.3


# ---------------- real browser: click navigation and the consent pre-check ----------------
HOME = """<html><body>
<nav><a id="toggle" href="/menu">New Vehicles</a><div id="sub" style="display:none"><a href="/fast">All New</a></div></nav>
<a id="slow" href="/slow">Slow page</a> <a id="fast" href="/fast">Fast page</a>
<script>document.getElementById('toggle').onclick = e => { e.preventDefault(); document.getElementById('sub').style.display = 'block'; };</script>
</body></html>"""


class Srv(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/slow":
            time.sleep(3.5)     # the navigation starts at once, the response is late: still a navigation
        body = (HOME if self.path == "/" else f"<html><title>{self.path}</title><body><h1>{self.path}</h1></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Srv)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def page():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        p = b.new_page()
        yield p
        b.close()


def test_a_click_that_only_opens_a_menu_is_recognised_quickly(server, page):
    page.goto(server + "/")
    t0 = time.time()
    with pytest.raises(Exception):
        _click_nav(page, page.locator("#toggle"), 30000)
    took = time.time() - t0
    assert took < browser.NAV_START_S + 1.5           # was a fixed 6 s expect_navigation timeout
    assert page.url == server + "/" and page.locator("#sub").is_visible()


def test_a_slow_page_that_did_start_navigating_is_not_a_failed_click(server, page):
    page.goto(server + "/")
    t0 = time.time()
    resp = _click_nav(page, page.locator("#slow"), 30000)
    assert resp is not None and resp.status == 200 and page.url.endswith("/slow") and time.time() - t0 >= 3.3


def test_a_fast_click_navigation_still_works(server, page):
    page.goto(server + "/")
    resp = _click_nav(page, page.locator("#fast"), 30000)
    assert resp.status == 200 and page.url.endswith("/fast")


class Log:
    def info(self, *a):
        pass


def test_consent_precheck_skips_the_role_queries_when_nothing_matches(page):
    page.set_content('<html><body><button>Accept all</button><a href="#x">Inventory</a><button>Search</button></body></html>')
    calls = []
    orig = page.get_by_role
    page.get_by_role = lambda *a, **k: (calls.append(a), orig(*a, **k))[1]
    try:
        assert dismiss_consent(page, Log()) is None and calls == []
    finally:
        del page.get_by_role


@pytest.mark.parametrize("html", [
    '<button onclick="window.clicked=1">Reject all</button>',
    '<span id="l1">Reject all</span><button aria-labelledby="l1" onclick="window.clicked=1"></button>',
    '<div id="host"></div><script>const r = document.getElementById("host").attachShadow({mode: "open"});'
    'r.innerHTML = \'<button id="b">Reject All</button>\'; r.getElementById("b").onclick = () => { window.clicked = 1; };</script>',
])
def test_consent_precheck_never_hides_a_control_the_role_query_finds(page, html):
    page.set_content(f"<html><body><p>We use cookies.</p>{html}<button>Accept all</button></body></html>")
    assert dismiss_consent(page, Log()) is not None and page.evaluate("window.clicked") == 1


def test_short_action_timeouts():
    assert browser.ACTION_TIMEOUT_MS <= 5000 and browser.NAVIGATION_TIMEOUT_MS >= 15000


# ---------------- result.json: timings, de-duplicated urls_visited ----------------
def test_result_has_per_step_timings_and_unique_urls_visited(mock):
    res, d = mock["run"]()
    r = result_json(d)
    assert len(r["urls_visited"]) == len(set(r["urls_visited"])) and r["urls_visited"][0] == "http://dealer.test/"
    t = r["timings"]
    assert set(t["stages"]) >= {"HOMEPAGE", "INVENTORY", "VDP", "FORM"}
    assert {"screenshot", "form.trigger_wait", "nav.settle"} <= set(t["steps"])
    assert all(set(v) == {"s", "n"} for v in t["steps"].values())


# ---------------- run_batch: dry runs in parallel, live strictly one at a time ----------------
def _fake_batch(monkeypatch, tmp_path, argv):
    import run_batch
    from leadbot.models import RunResult, StageResult
    state = {"now": 0, "max": 0, "order": []}
    lock = threading.Lock()

    def fake_run(url, live, headed, channel, out, allow, ledger_path, budget_s=120.0):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.3)
        with lock:
            state["now"] -= 1
            state["order"].append(url)
        r = RunResult(input_url=url, live=live, status="CONFIRMED" if live else "DRY_RUN_OK", reason="x")
        r.stages.append(StageResult("SUBMIT" if live else "FORM", True, "x"))
        return r, tmp_path

    f = tmp_path / "u.txt"
    f.write_text("".join(f"https://s{i}.example/\n" for i in range(6)))
    monkeypatch.setattr(run_batch, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["run_batch", str(f), "--out", str(tmp_path / "o"), "--ledger", str(tmp_path / "l.json")] + argv)
    run_batch.main()
    md = sorted((tmp_path / "o").glob("summary_*.md"))[-1].read_text(encoding="utf-8")
    return state, md


def test_dry_batch_runs_sites_in_parallel_and_keeps_the_input_order(monkeypatch, tmp_path):
    state, md = _fake_batch(monkeypatch, tmp_path, ["--dry-run", "--workers", "3"])
    assert state["max"] == 3
    rows = [ln for ln in md.splitlines() if ln.startswith("| https://")]
    assert [r.split(" | ")[0][2:] for r in rows] == [f"https://s{i}.example/" for i in range(6)]   # input order, not finish order
    assert "dry, 3 worker(s)" in md


def test_live_batch_is_strictly_sequential_whatever_workers_says(monkeypatch, tmp_path):
    state, md = _fake_batch(monkeypatch, tmp_path, ["--live", "--max-live", "6", "--workers", "5"])
    assert state["max"] == 1 and state["order"] == [f"https://s{i}.example/" for i in range(6)]
    assert "live, sequential" in md
