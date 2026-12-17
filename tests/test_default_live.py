"""The default mode is LIVE (a real submission); --dry-run gives the old behaviour. Nothing here touches the network or a browser:
pipeline.run / the per-site subprocess are replaced by stubs."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import run_batch
from leadbot import cli


def stub_run(calls):
    def fake(url, live, headed, channel, out, allow, ledger_path, budget_s=120.0, verify_budget_s=20.0):
        calls.append({"url": url, "live": live, "allow": allow})
        return SimpleNamespace(status="CONFIRMED" if live else "DRY_RUN_OK", reason="x"), Path("runs/x")
    return fake


def test_cli_default_is_live_and_prints_the_banner_first(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "run", stub_run(calls))
    assert cli.main(["https://www.example-dealer.com/"]) == 0
    out = capsys.readouterr().out
    assert calls == [{"url": "https://www.example-dealer.com/", "live": True, "allow": False}]
    assert out.splitlines()[0] == "LIVE: submitting to example-dealer.com"      # printed before anything else


def test_cli_dry_run_flag_restores_the_old_behaviour_and_prints_no_live_banner(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "run", stub_run(calls))
    assert cli.main(["https://www.example-dealer.com/", "--dry-run"]) == 0
    assert calls[0]["live"] is False and "LIVE:" not in capsys.readouterr().out


def test_cli_live_flag_is_still_accepted_and_changes_nothing(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "run", stub_run(calls))
    cli.main(["https://www.example-dealer.com/", "--live"])
    assert calls[0]["live"] is True and capsys.readouterr().out.startswith("LIVE: submitting to example-dealer.com")


def test_cli_rejects_dry_run_with_live(monkeypatch):
    monkeypatch.setattr(cli, "run", stub_run([]))
    with pytest.raises(SystemExit) as e:
        cli.main(["https://www.example-dealer.com/", "--dry-run", "--live"])
    assert e.value.code == 2


def test_cli_banner_uses_the_ledger_domain_for_subdomains(monkeypatch, capsys):
    monkeypatch.setattr(cli, "run", stub_run([]))
    cli.main(["https://shop.example-dealer.com/inventory"])
    assert capsys.readouterr().out.startswith("LIVE: submitting to example-dealer.com")


def test_help_says_the_default_is_a_live_submission():
    p = subprocess.run([sys.executable, "-m", "leadbot", "--help"], capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])
    text = " ".join(p.stdout.split())            # --help exits before any browser starts; argparse wraps lines
    assert "--dry-run" in text and "the default is a LIVE submission" in text


# ---------------- run_batch ----------------
def batch(monkeypatch, tmp_path, argv):
    f = tmp_path / "u.txt"
    f.write_text("https://a.com\nhttps://b.com\nhttps://c.com\n")
    calls = []
    monkeypatch.setattr(run_batch, "run", stub_run(calls))
    monkeypatch.setattr("sys.argv", ["run_batch", str(f), "--out", str(tmp_path / "o"), "--ledger", str(tmp_path / "l.json")] + argv)
    return calls


def test_batch_without_flags_is_live_and_needs_max_live(monkeypatch, tmp_path):
    calls = batch(monkeypatch, tmp_path, [])
    with pytest.raises(SystemExit) as e:
        run_batch.main()
    assert e.value.code == 2 and calls == []                       # refused before any site was touched


def test_batch_default_live_with_max_live_submits_sequentially_and_stops_at_the_cap(monkeypatch, tmp_path):
    calls = batch(monkeypatch, tmp_path, ["--max-live", "2"])
    cols = {c: "" for c in run_batch.COLS}
    monkeypatch.setattr(run_batch, "one_site", lambda u, a: (calls.append({"url": u, "live": a.live}) or cols | {"site": u, "status": "CONFIRMED"}, True))
    run_batch.main()
    assert [c["url"] for c in calls] == ["https://a.com", "https://b.com"] and all(c["live"] for c in calls)   # the third never ran


def test_batch_dry_run_needs_no_max_live_and_never_goes_live(monkeypatch, tmp_path):
    calls = batch(monkeypatch, tmp_path, ["--dry-run"])
    run_batch.main()
    assert sorted(c["url"] for c in calls) == ["https://a.com", "https://b.com", "https://c.com"] and not any(c["live"] for c in calls)


def test_batch_subprocess_command_carries_the_mode_explicitly(monkeypatch, tmp_path):
    seen = []

    def fake_subprocess_run(cmd, **kw):
        seen.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(run_batch.subprocess, "run", fake_subprocess_run)
    for live in (True, False):
        with pytest.raises(RuntimeError):
            run_batch.run("https://a.com", live, False, None, tmp_path, False, tmp_path / "l.json")
    assert "--live" in seen[0] and "--dry-run" not in seen[0]
    assert "--dry-run" in seen[1] and "--live" not in seen[1]


def test_batch_rejects_dry_run_with_live(monkeypatch, tmp_path):
    batch(monkeypatch, tmp_path, ["--dry-run", "--live"])
    with pytest.raises(SystemExit) as e:
        run_batch.main()
    assert e.value.code == 2
