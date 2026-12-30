"""A heartbeat-only progress ticker must not hold a requested graceful restart.

A ``terminal(background=true, heartbeat=180)`` ticker (e.g. status_tick.py) is a long-lived
process whose watcher sits in ``runner._live_process_watchers`` for hours; ``process_units``
counted it like work whose completion will deliver a turn, so ``restart_when_idle`` waited on
the ticker (observed: "Restart still waiting after 1800s ... process(... pid=3519705)"). A
heartbeat asked without notify intent is a progress post, not work, and no longer holds the
restart; a notify-on-exit process and a heartbeat + notify process still do.
"""

import json
from types import SimpleNamespace

import terminal_backends.process_registry as pr
from gateway.restart_when_idle import process_units


def _runner(proc_id: str) -> SimpleNamespace:
    return SimpleNamespace(_live_process_watchers={proc_id})


def _fake_registry(session):
    return SimpleNamespace(get=lambda pid: session if pid == session.id else None)


def test_heartbeat_only_ticker_does_not_hold_the_restart(monkeypatch):
    session = pr.ProcessSession(id="proc_tick", command="status_tick.py", notify_on_complete=True,
                                heartbeat_seconds=180, heartbeat_only=True, started_at=0.0)
    monkeypatch.setattr(pr, "process_registry", _fake_registry(session))
    assert process_units(_runner("proc_tick"), now=10.0) == []


def test_notify_watcher_without_heartbeat_still_holds_the_restart(monkeypatch):
    session = pr.ProcessSession(id="proc_train", command="python train.py", notify_on_complete=True,
                                started_at=0.0)
    monkeypatch.setattr(pr, "process_registry", _fake_registry(session))
    units = process_units(_runner("proc_train"), now=10.0)
    assert [u["process_id"] for u in units] == ["proc_train"]
    assert units[0]["kind"] == "process" and units[0]["exited"] is False


def test_heartbeat_with_notify_intent_still_holds_the_restart(monkeypatch):
    session = pr.ProcessSession(id="proc_job", command="python job.py", notify_on_complete=True,
                                heartbeat_seconds=180, heartbeat_only=False, started_at=0.0)
    monkeypatch.setattr(pr, "process_registry", _fake_registry(session))
    assert [u["process_id"] for u in process_units(_runner("proc_job"), now=10.0)] == ["proc_job"]


def test_terminal_dispatch_marks_heartbeat_only_only_without_notify_intent(monkeypatch):
    from tools import terminal_tool as tt

    captured = {}

    def fake_terminal_tool(**kwargs):
        captured.clear()
        captured.update(kwargs)
        return json.dumps({"output": "Background process started", "session_id": "proc_x", "exit_code": 0})

    monkeypatch.setattr(tt, "terminal_tool", fake_terminal_tool)
    dispatch = tt._handle_terminal

    # heartbeat alone = a progress ticker
    dispatch({"command": "sleep 1", "background": True, "heartbeat": 120})
    assert captured["heartbeat"] == 120 and captured["notify_on_complete"] is True
    assert captured["heartbeat_only"] is True

    # heartbeat + notify=true = explicit notify intent: still holds the restart
    dispatch({"command": "sleep 1", "background": True, "notify": True, "heartbeat": 120})
    assert captured["heartbeat_only"] is False and captured["notify_on_complete"] is True

    # heartbeat + watch pattern list = notify intent
    dispatch({"command": "sleep 1", "background": True, "notify": ["DONE"], "heartbeat": 120})
    assert captured["heartbeat_only"] is False

    # notify alone: no heartbeat at all
    dispatch({"command": "sleep 1", "background": True, "notify": True})
    assert captured["heartbeat_only"] is False and captured["heartbeat"] == 0
