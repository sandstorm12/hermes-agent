"""M3 lab jobs (S3-49): the job store, start/stop, status refresh and the CLI round trip."""
import contextlib
import io
import json
import sys
import time

import agent.lab_jobs as lj


def _wait(p, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if p.exists():
            return p.read_text(encoding="utf-8")
        time.sleep(0.05)
    return None


def _script(tmp_path, name, marker):
    script = tmp_path / name
    script.write_text(
        "import pathlib, time\n"
        f"pathlib.Path({str(marker)!r}).write_text('ok')\n"
        "time.sleep(30)\n", encoding="utf-8")
    return script


def _run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = lj.main(argv)
    out = buf.getvalue().strip().splitlines()
    return rc, (json.loads(out[-1]) if out else None)


def test_start_job_runs_and_records(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    marker = tmp_path / "marker.txt"
    script = _script(tmp_path, "job.py", marker)
    rec = lj.start_job("demo", [sys.executable, str(script)])
    try:
        assert rec["name"] == "demo" and rec["status"] == "running" and rec["pid"] > 0
        assert rec["log"].endswith("state/lab_jobs/demo.log")
        assert _wait(marker) == "ok"
        store = json.loads(lj.store_path().read_text(encoding="utf-8"))
        assert store["jobs"]["demo"]["pid"] == rec["pid"]
        assert store["jobs"]["demo"]["command"][1] == str(script)
        assert lj.pid_alive(rec["pid"])
    finally:
        stopped = lj.stop_job("demo")
    assert stopped["status"] == "stopped" and stopped.get("stopped")
    assert not lj.pid_alive(rec["pid"])


def test_stop_job_gone_pid_still_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    lj.save_store({"jobs": {"old": {"name": "old", "command": ["true"], "pid": 999999,
                                    "status": "running", "started": "2026-12-30T09:00:00"}}})
    rec = lj.stop_job("old")
    assert rec["status"] == "stopped"
    assert lj.load_store()["jobs"]["old"]["status"] == "stopped"


def test_stop_unknown_job_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    try:
        lj.stop_job("nope")
    except KeyError:
        pass
    else:
        raise AssertionError("stop_job on an unknown name must raise KeyError")


def test_job_status_refreshes_dead_pid_to_exited(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    lj.save_store({"jobs": {"gone": {"name": "gone", "command": ["true"], "pid": 999999,
                                     "status": "running", "started": "2026-12-30T09:00:00"}}})
    rec = lj.job_status("gone")
    assert rec["status"] == "exited" and rec.get("exited")
    assert lj.load_store()["jobs"]["gone"]["status"] == "exited"


def test_start_job_rejects_empty_name_or_command(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for args in (("", ["true"]), ("x", [])):
        try:
            lj.start_job(*args)
        except ValueError:
            pass
        else:
            raise AssertionError("empty name/command must raise ValueError")


def test_cli_start_status_stop_list_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    marker = tmp_path / "cli_marker.txt"
    script = _script(tmp_path, "cli_job.py", marker)
    rc, rec = _run_cli(["start", "cli-demo", "--", sys.executable, str(script)])
    try:
        assert rc == 0 and rec["name"] == "cli-demo" and rec["status"] == "running", rec
        assert _wait(marker) == "ok"
        rc, rec2 = _run_cli(["status", "cli-demo"])
        assert rc == 0 and rec2["status"] == "running", rec2
        rc, rows = _run_cli(["list"])
        assert rc == 0 and [r["name"] for r in rows] == ["cli-demo"], rows
    finally:
        rc, rec3 = _run_cli(["stop", "cli-demo"])
    assert rc == 0 and rec3["status"] == "stopped", rec3
    rc, err = _run_cli(["stop", "missing"])
    assert rc == 2 and "error" in err, err
