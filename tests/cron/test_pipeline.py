"""S2-22 stalled pipeline: a declared stage chain advances itself on the scheduler tick.

A pipeline in ``state/pipeline.json`` starts stage 0 on the first sweep; the ``done`` regex in the
current attempt's log -> the next stage starts (last stage -> ``status done`` + one notice); a
stage that ends without its done predicate is retried up to ``max_attempts`` then the pipeline
is ``failed`` + one notice; a ``check`` command (exit 0 = active) gates a stage whose process is
not ours; a missing store is a no-op; a corrupt store is left untouched.
"""
import json
import time
from datetime import datetime, timedelta

import pytest  # noqa: F401  (stubbed by the mini runner)

from cron import pipeline
from cron import scheduler_tick


def _now():
    return datetime.now().astimezone()


def _stage(tmp_path, name, cmd, done=None, **kw):
    stage = {"name": name, "run": ["/bin/sh", "-c", cmd], "log": str(tmp_path / f"{name}.log")}
    if done:
        stage["done"] = done
    stage.update(kw)
    return stage


def _store(tmp_path, pipelines):
    path = tmp_path / "pipeline.json"
    path.write_text(json.dumps({"version": 1, "pipelines": pipelines}), encoding="utf-8")
    return path


def _wait_until(pred, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if pred():
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def _notices():
    seen = []

    def notify(p, text, failure):
        seen.append((p.get("id"), text, failure))

    return seen, notify


def test_chain_advances_on_done_and_finishes_with_one_notice(tmp_path):
    store = _store(tmp_path, [{
        "id": "demo", "status": "running",
        "stages": [_stage(tmp_path, "a", "echo DONE A", done="DONE A"),
                   _stage(tmp_path, "b", "echo DONE B", done="DONE B")],
    }])
    seen, notify = _notices()
    acts = pipeline.sweep(store=store, notify=notify)
    assert any(a["action"] == "started" and a["stage"] == "a" for a in acts)
    assert _wait_until(lambda: "DONE A" in (tmp_path / "a.log").read_text())
    acts = pipeline.sweep(store=store, notify=notify)
    assert any(a["action"] == "started" and a["stage"] == "b" for a in acts)
    assert _wait_until(lambda: "DONE B" in (tmp_path / "b.log").read_text())
    acts = pipeline.sweep(store=store, notify=notify)
    doc = json.loads(store.read_text())
    p = doc["pipelines"][0]
    assert p["status"] == "done" and p["cursor"] == 2
    assert len(seen) == 1 and seen[0][0] == "demo" and seen[0][2] is False
    assert "done" in seen[0][1].lower()
    events = [h["event"] for h in p["history"]]
    assert events.count("started") == 2 and "pipeline_done" in events
    assert any(a["action"] == "done" for a in acts)
    # a done pipeline is never advanced again
    assert pipeline.sweep(store=store, notify=notify) == []


def test_failing_stage_retries_then_fails_with_one_notice(tmp_path):
    store = _store(tmp_path, [{
        "id": "bad", "status": "running", "max_attempts": 2,
        "stages": [_stage(tmp_path, "a", "echo boom; exit 3", done="DONE A")],
    }])
    seen, notify = _notices()
    acts = pipeline.sweep(store=store, notify=notify)
    assert any(a["action"] == "started" for a in acts)
    log = tmp_path / "a.log"
    assert _wait_until(lambda: log.read_text().count("[pipeline-exit 3]") >= 1)
    acts = pipeline.sweep(store=store, notify=notify)
    assert any(a["action"] == "retry" for a in acts)
    assert _wait_until(lambda: log.read_text().count("[pipeline-exit 3]") >= 2)
    acts = pipeline.sweep(store=store, notify=notify)
    p = json.loads(store.read_text())["pipelines"][0]
    assert p["status"] == "failed" and p["attempts"] == 2
    assert len(seen) == 1 and seen[0][2] is True
    assert "failed" in seen[0][1].lower() and "'a'" in seen[0][1] and str(log) in seen[0][1]
    assert any(a["action"] == "failed" for a in acts)


def test_exit_zero_with_unmet_done_predicate_is_a_failure(tmp_path):
    store = _store(tmp_path, [{
        "id": "unmet", "status": "running", "max_attempts": 1,
        "stages": [_stage(tmp_path, "a", "echo hello", done="DONE A")],
    }])
    seen, notify = _notices()
    pipeline.sweep(store=store, notify=notify)
    log = tmp_path / "a.log"
    assert _wait_until(lambda: "[pipeline-exit 0]" in log.read_text())
    pipeline.sweep(store=store, notify=notify)
    p = json.loads(store.read_text())["pipelines"][0]
    assert p["status"] == "failed" and len(seen) == 1
    assert "done predicate unmet" in seen[0][1]


def test_stage_without_done_predicate_succeeds_on_exit_zero(tmp_path):
    store = _store(tmp_path, [{
        "id": "plain", "status": "running",
        "stages": [_stage(tmp_path, "a", "true"),
                   _stage(tmp_path, "b", "true")],
    }])
    seen, notify = _notices()
    pipeline.sweep(store=store, notify=notify)
    log = tmp_path / "a.log"
    assert _wait_until(lambda: "[pipeline-exit 0]" in log.read_text())
    pipeline.sweep(store=store, notify=notify)
    assert _wait_until(lambda: "[pipeline-exit 0]" in (tmp_path / "b.log").read_text())
    pipeline.sweep(store=store, notify=notify)
    p = json.loads(store.read_text())["pipelines"][0]
    assert p["status"] == "done" and len(seen) == 1


def test_check_command_active_holds_and_inactive_unmet_fails(tmp_path):
    stage = _stage(tmp_path, "a", "true", done="DONE A", check="true")
    p = {"id": "chk", "status": "running", "max_attempts": 1, "stages": [stage],
         "runtime": {"stage": "a", "pid": None, "started_at": _now().isoformat()}}
    store = _store(tmp_path, [p])
    (tmp_path / "a.log").write_text("hello\n[pipeline-exit 0]\n", encoding="utf-8")
    seen, notify = _notices()
    assert pipeline.sweep(store=store, notify=notify) == []
    saved = json.loads(store.read_text())["pipelines"][0]
    assert saved["status"] == "running" and saved.get("cursor", 0) == 0 and not seen
    # the unit is gone and the done predicate never matched -> failed (one attempt allowed)
    stage["check"] = "false"
    store.write_text(json.dumps({"version": 1, "pipelines": [p]}), encoding="utf-8")
    pipeline.sweep(store=store, notify=notify)
    saved = json.loads(store.read_text())["pipelines"][0]
    assert saved["status"] == "failed" and len(seen) == 1
    assert "check inactive, done predicate unmet" in seen[0][1]


def test_check_inactive_with_done_matched_advances(tmp_path):
    stage = _stage(tmp_path, "a", "true", done="DONE A", check="false")
    p = {"id": "chk2", "status": "running", "stages": [stage, _stage(tmp_path, "b", "true")],
         "runtime": {"stage": "a", "pid": None, "started_at": _now().isoformat()}}
    store = _store(tmp_path, [p])
    (tmp_path / "a.log").write_text("all good\nDONE A\n", encoding="utf-8")
    acts = pipeline.sweep(store=store, notify=lambda *a: None)
    saved = json.loads(store.read_text())["pipelines"][0]
    assert saved["cursor"] == 1 and saved["runtime"]["stage"] == "b"
    assert any(a["action"] == "started" and a["stage"] == "b" for a in acts)


def test_missing_store_is_a_noop(tmp_path):
    store = tmp_path / "pipeline.json"
    assert pipeline.sweep(store=store) == []
    assert not store.exists()


def test_corrupt_store_is_left_untouched(tmp_path):
    store = tmp_path / "pipeline.json"
    store.write_text("{{{ not json", encoding="utf-8")
    assert pipeline.sweep(store=store) == []
    assert store.read_text() == "{{{ not json"


def test_done_and_failed_pipelines_are_not_advanced(tmp_path):
    stages = [_stage(tmp_path, "a", "echo DONE A", done="DONE A")]
    store = _store(tmp_path, [
        {"id": "d", "status": "done", "stages": stages},
        {"id": "f", "status": "failed", "stages": stages},
        {"id": "p", "status": "paused", "stages": stages},
    ])
    before = store.read_text()
    assert pipeline.sweep(store=store) == []
    assert store.read_text() == before
    assert not (tmp_path / "a.log").exists()


def test_timeout_kills_the_stage_and_fails(tmp_path):
    store = _store(tmp_path, [{
        "id": "slow", "status": "running", "max_attempts": 1,
        "stages": [_stage(tmp_path, "a", "sleep 30", done="DONE A", timeout_s=1)],
    }])
    seen, notify = _notices()
    t0 = _now()
    pipeline.sweep(now=t0, store=store, notify=notify)
    p = json.loads(store.read_text())["pipelines"][0]
    pid = p["runtime"]["pid"]
    pipeline.sweep(now=t0 + timedelta(seconds=5), store=store, notify=notify)
    p = json.loads(store.read_text())["pipelines"][0]
    assert p["status"] == "failed" and len(seen) == 1
    assert "timeout" in seen[0][1].lower()
    deadline = time.time() + 5
    while time.time() < deadline:
        pipeline._reap()
        if not pipeline._pid_alive(pid):
            break
        time.sleep(0.05)
    assert not pipeline._pid_alive(pid)


def test_tick_wiring_logs_and_swallows_errors(monkeypatch):
    class _Log:
        def __init__(self):
            self.info_calls, self.warning_calls = [], []

        def info(self, *a, **k):
            self.info_calls.append(a)

        def warning(self, *a, **k):
            self.warning_calls.append(a)

    class _Sched:
        logger = _Log()

    sched = _Sched()
    monkeypatch.setattr(pipeline, "sweep", lambda *a, **k: [{"id": "x", "action": "started"}])
    scheduler_tick._pipeline_sweep(sched)
    assert any("Pipeline sweep" in str(x) for x in sched.logger.info_calls)

    def boom(*a, **k):
        raise RuntimeError("bad store")

    monkeypatch.setattr(pipeline, "sweep", boom)
    scheduler_tick._pipeline_sweep(sched)
    assert any("Pipeline sweep failed" in str(x) for x in sched.logger.warning_calls)
