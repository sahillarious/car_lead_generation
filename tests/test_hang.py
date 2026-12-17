"""Hang protection: the post-click watchdog, the per-site budget, evidence written as it arrives.

The hang tests run the real CLI in a SUBPROCESS against a local HTTP server (127.0.0.1) whose lead endpoint never
finishes its response, because a hard watchdog exit (os._exit) cannot be tested in-process. Nothing touches the
network and nothing is a real dealership."""
import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from leadbot.budget import SiteTimeout
from leadbot.watchdog import Watchdog
from test_live import HOME_HTML, INV_HTML, vdp_html  # the same mock dealership pages

ROOT = Path(__file__).resolve().parents[1]


# ---------------- watchdog unit tests (no browser) ----------------
def _wd():
    fired, exited = [], []
    wd = Watchdog(exit_fn=exited.append, tick=0.02)
    return wd, fired, exited, lambda name: (fired.append(name), 7)[1]


def test_watchdog_fires_handler_and_exits_with_its_code_while_main_thread_is_blocked():
    wd, fired, exited, h = _wd()
    wd.arm("post_click", 0.2, h)
    time.sleep(0.6)  # the 'stuck Playwright call'
    assert fired == ["post_click"] and exited == [7]


def test_watchdog_disarm_and_close_prevent_firing():
    wd, fired, exited, h = _wd()
    wd.arm("a", 0.1, h)
    wd.disarm("a")
    wd.arm("b", 0.1, h)
    wd.close()
    time.sleep(0.4)
    assert not fired and not exited


def test_watchdog_guard_bounds_one_call_and_names_it():
    wd, fired, exited, h = _wd()
    wd.arm("post_click", 30, h)
    with wd.guard("response_body", 0.15, h):
        time.sleep(0.5)
    assert fired == ["response_body"] and exited == [7]  # the per-call guard, not the 30 s phase deadline


def test_watchdog_guard_that_returns_in_time_never_fires():
    wd, fired, exited, h = _wd()
    with wd.guard("x", 0.3, h):
        time.sleep(0.05)
    time.sleep(0.5)
    assert not fired


def test_site_timeout_cannot_be_swallowed_by_except_exception():
    with pytest.raises(SiteTimeout):
        try:
            raise SiteTimeout("x")
        except Exception:  # noqa: BLE001 - this is exactly the pattern that must NOT catch it
            pytest.fail("swallowed")


# ---------------- real-process hang tests ----------------
class Dealer(BaseHTTPRequestHandler):
    mode = "hang_body"

    def log_message(self, *a):
        pass

    def _html(self, body, status=200):
        b = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            return self._html(HOME_HTML)
        if path == "/new-inventory/":
            return self._html(INV_HTML)
        if path.startswith("/new/"):
            return self._html(vdp_html("silent", False).replace("</body>", "") + (
                "<script>document.addEventListener('submit', () => setTimeout(() => { location.href = '/stall'; }, 300));</script></body>"
                if self.mode == "nav_stall" else "</body>"))
        if path == "/stall":  # a page that commits headers and a few bytes, then never finishes
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"<html><body><p>Working")
            self.wfile.flush()
            time.sleep(120)
            return
        self._html("nf", 404)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if self.mode == "huge_body":  # declares 50 MB, sends a little, stalls: the body must be SKIPPED, never read
            self.send_header("Content-Length", "50000000")
            self.end_headers()
            self.wfile.write(b'{"success": true, "pad": "' + b"x" * 900)
            self.wfile.flush()
            time.sleep(120)
        elif self.mode == "hang_body":  # headers arrive, the body never completes: response.json() would block forever
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b'{"succ')
            self.wfile.flush()
            time.sleep(120)
        else:
            body = b'{"success": true}'
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


@pytest.fixture
def dealer():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), type("D", (Dealer,), {}))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def run_cli(srv, tmp_path, mode, verify_budget=12, extra=()):
    srv.RequestHandlerClass.mode = mode
    out, led = tmp_path / "runs", tmp_path / "submitted.json"
    t0 = time.time()
    p = subprocess.run([sys.executable, "-m", "leadbot", f"http://127.0.0.1:{srv.server_port}/", "--live", "--out", str(out),
                        "--ledger", str(led), "--browser-channel", "chromium", "--verify-budget", str(verify_budget), *extra],
                       cwd=ROOT, capture_output=True, text=True, timeout=150)
    d = next(out.iterdir())
    return p, d, json.loads((d / "result.json").read_text()), json.loads(led.read_text()), time.time() - t0


def test_response_body_that_never_completes_ends_as_verify_timeout_within_budget(dealer, tmp_path):
    p, d, r, led, _ = run_cli(dealer, tmp_path, "hang_body", verify_budget=12)
    assert r["status"] == "SUBMITTED_UNCONFIRMED" and r["reason"] == "VERIFY_TIMEOUT", p.stdout[-600:]
    assert "http_post_ok" in r["signals"]                                  # the 200 on the lead POST was collected before the stall
    assert r["verdict"]["evidence"]["lead_post"]["status"] == 200          # ...and so was the response's status
    assert r["verdict"]["negatives"]["stalled_in"] == "response_body"      # the per-call guard fired, not just the phase deadline
    # finished inside the budget: result.json was written within verify_budget (+ slack) of the ledger's pre-click entry
    at = time.mktime(time.strptime(next(iter(led["domains"].values()))["attempts"][0]["at"], "%Y-%m-%dT%H:%M:%S"))
    assert (d / "result.json").stat().st_mtime - at <= 12 + 3
    # evidence written as it arrived
    ev = [json.loads(x) for x in (d / "network_events.jsonl").read_text().splitlines()]
    assert ev and ev[0]["method"] == "POST" and "test@gmail.com" not in json.dumps(ev)
    assert any("post_click_2s" in x.name for x in d.glob("*.png"))
    assert (d / "verdict.json").exists() and (d / "submit_network.json").exists()
    assert [s["stage"] for s in r["stages"]][-2:] == ["SUBMIT", "VERIFY"]
    # ledger: outcome filled in (not left as a crash), still counted as 'may have created a lead'
    att = next(iter(led["domains"].values()))["attempts"][0]
    assert att["status"] == "SUBMITTED_UNCONFIRMED" and att["reason"] == "VERIFY_TIMEOUT"
    assert p.returncode == 1 and "VERIFY_TIMEOUT" in p.stdout


def test_frame_navigating_to_a_stalled_page_mid_poll_still_finishes_within_budget(dealer, tmp_path):
    p, d, r, led, _ = run_cli(dealer, tmp_path, "nav_stall", verify_budget=12)
    # a stalled navigation is not proof the submit failed: any honest verdict is fine, a hang or a missing file is not
    assert r["status"] in ("CONFIRMED", "SUBMITTED_UNCONFIRMED"), p.stdout[-600:]
    assert r["verdict"]["signals"] and next(iter(led["domains"].values()))["attempts"][0]["status"] == r["status"]
    at = time.mktime(time.strptime(next(iter(led["domains"].values()))["attempts"][0]["at"], "%Y-%m-%dT%H:%M:%S"))
    assert (d / "result.json").stat().st_mtime - at <= 12 + 3 and (d / "verdict.json").exists()


def test_site_budget_ends_the_run_as_timeout_with_a_screenshot(dealer, tmp_path):
    srv = dealer
    srv.RequestHandlerClass.mode = "ok"
    out = tmp_path / "runs"
    p = subprocess.run([sys.executable, "-m", "leadbot", f"http://127.0.0.1:{srv.server_port}/", "--out", str(out), "--dry-run",
                        "--browser-channel", "chromium", "--budget", "2"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    d = next(out.iterdir())
    r = json.loads((d / "result.json").read_text())
    assert r["status"] == "TIMEOUT" and "SITE_BUDGET" in r["reason"], p.stdout[-500:]
    assert any("timeout" in x.name for x in d.glob("*.png")) and r["stages"][-1]["reason"] == "SITE_BUDGET"


def test_partial_result_json_is_written_after_every_stage(dealer, tmp_path, monkeypatch):
    from leadbot import evidence
    seen = []
    orig = evidence.Evidence.write_result
    monkeypatch.setattr(evidence.Evidence, "write_result", lambda self, res: (seen.append((res.status, len(res.stages))), orig(self, res))[1])
    from leadbot import pipeline
    dealer.RequestHandlerClass.mode = "ok"
    pipeline.run(f"http://127.0.0.1:{dealer.server_port}/", False, False, "chromium", tmp_path / "runs", ledger_path=tmp_path / "l.json")
    assert [n for s, n in seen if s == "IN_PROGRESS"] == [0, 1, 2, 3, 4]       # start, then after HOMEPAGE, INVENTORY, VDP, FORM
    assert seen[-1][0] == "DRY_RUN_OK"
