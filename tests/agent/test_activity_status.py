"""S2-27 activity status: registry, parser, text and the gateway watcher loop."""
import asyncio


def test_parse_unit_launch_forms():
    from agent.activity_status import parse_unit_launch as p

    cmd = ("systemd-run --user --unit=lab-x --collect "
           "--property=StandardOutput=append:/tmp/x.log /usr/bin/python3 run.py")
    assert p(cmd) == {"name": "lab-x", "log": "/tmp/x.log"}
    assert p("systemd-run --user -u lab-y /bin/true") == {"name": "lab-y", "log": ""}
    assert p("systemd-run --user --unit lab-z /bin/true") == {"name": "lab-z", "log": ""}
    assert p("systemd-run --user --unit=lab-q.service /bin/true")["name"] == "lab-q"
    assert p("ls -la") is None
    assert p("echo systemd-run") is None
    assert p("") is None
    assert p(None) is None


def test_record_load_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a

    assert a.record_unit("sess-1", "lab-a", log="/tmp/a.log", now=1000.0)
    assert a.record_unit("sess-1", "lab-b", now=1010.0)
    items = a.load("sess-1", now=1020.0)
    assert [it["name"] for it in items] == ["lab-a", "lab-b"]
    assert items[0]["log"] == "/tmp/a.log"

    # dedup by name, newest start wins
    assert a.record_unit("sess-1", "lab-a", log="/tmp/a2.log", now=1030.0)
    items = a.load("sess-1", now=1040.0)
    assert [it["name"] for it in items] == ["lab-b", "lab-a"]
    assert items[-1]["log"] == "/tmp/a2.log"

    # entries older than MAX_AGE_S are dropped on load
    after = a.load("sess-1", now=1010.0 + a.MAX_AGE_S + 1)
    assert [it["name"] for it in after] == ["lab-a"]

    a.clear("sess-1")
    assert a.load("sess-1", now=1040.0) == []
    assert not a.record_unit("", "lab-a")
    assert not a.record_unit("sess-1", "bad name!")


def test_prune_keeps_active_and_rewrites(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a

    a.record_unit("s", "lab-live", now=100.0)
    a.record_unit("s", "lab-dead", now=101.0)
    kept = a.prune("s", active_fn=lambda n: n == "lab-live", now=200.0)
    assert [it["name"] for it in kept] == ["lab-live"]
    assert [it["name"] for it in a.load("s", now=200.0)] == ["lab-live"]
    assert a.prune("s", active_fn=lambda n: False, now=300.0) == []
    assert a.load("s", now=300.0) == []


def test_progress_from_log(tmp_path):
    from agent.activity_status import progress_from_log

    p = tmp_path / "u.log"
    p.write_text("epoch 1\n 8%|\u258a         | 8/20 [09:41<13:36, 68.05s/it]\n", encoding="utf-8")
    assert progress_from_log(str(p)) == "8/20"
    p.write_text("just a line\n", encoding="utf-8")
    assert progress_from_log(str(p)) == ""
    assert progress_from_log(str(tmp_path / "missing.log")) == ""
    assert progress_from_log("") == ""


def test_status_and_done_text():
    from agent.activity_status import done_text, status_text

    items = [{"name": "lab-x", "started_at": 1000.0}]
    assert status_text(items, now=1000.0 + 12 * 60 + 5) == "\u23f3 lab-x \u00b7 12m"
    assert done_text(items, now=1000.0 + 18 * 60) == "\u2705 lab-x done \u00b7 18m"
    two = [{"name": "a", "started_at": 0.0}, {"name": "b", "started_at": 60.0}]
    assert status_text(two, now=180.0) == "\u23f3 2 jobs: a \u00b7 3m | b \u00b7 2m"
    assert done_text(two, now=180.0) == "\u2705 2 jobs done: a done \u00b7 3m | b done \u00b7 2m"
    assert status_text([], now=0) == ""
    assert done_text([], now=0) == ""


class _Res:
    def __init__(self, ok=True, message_id=None):
        self.success = ok
        self.message_id = message_id


class _Adapter:
    def __init__(self, fail=False):
        self.sent = []
        self.edited = []
        self.fail = fail
        self.n = 0

    async def send(self, chat_id, text, metadata=None):
        if self.fail:
            raise RuntimeError("send failed")
        self.n += 1
        self.sent.append((chat_id, text))
        return _Res(True, "m%d" % self.n)

    async def edit_message(self, chat_id, message_id, text):
        if self.fail:
            raise RuntimeError("edit failed")
        self.edited.append((chat_id, message_id, text))
        return _Res(True)


def test_watch_sends_edits_then_done(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a
    from gateway.activity_status import watch_session_work

    a.record_unit("sess-w", "lab-x", now=1000.0)
    clock = {"t": 1000.0}
    checks = {"n": 0}

    def active(name):
        checks["n"] += 1
        return checks["n"] <= 2

    async def sleep_fn(_sec):
        clock["t"] += 120.0

    adapter = _Adapter()
    asyncio.run(watch_session_work(
        "sess-w", adapter, "chat-1", interval=60, active_fn=active,
        now_fn=lambda: clock["t"], sleep_fn=sleep_fn,
    ))
    assert adapter.sent == [("chat-1", "\u23f3 lab-x \u00b7 0m")]
    assert adapter.edited == [
        ("chat-1", "m1", "\u23f3 lab-x \u00b7 2m"),
        ("chat-1", "m1", "\u2705 lab-x done \u00b7 4m"),
    ]
    assert a.load("sess-w", now=1240.0) == []


def test_watch_no_work_no_message(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway.activity_status import watch_session_work

    adapter = _Adapter()
    asyncio.run(watch_session_work(
        "sess-none", adapter, "chat-1", interval=60, active_fn=lambda n: True,
        now_fn=lambda: 0.0,
    ))
    assert adapter.sent == [] and adapter.edited == []


def test_watch_finished_before_first_tick_no_message(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a
    from gateway.activity_status import watch_session_work

    a.record_unit("sess-f", "lab-x", now=100.0)
    adapter = _Adapter()
    asyncio.run(watch_session_work(
        "sess-f", adapter, "chat-1", interval=60, active_fn=lambda n: False,
        now_fn=lambda: 110.0,
    ))
    assert adapter.sent == [] and adapter.edited == []
    assert a.load("sess-f", now=110.0) == []


def test_watch_adapter_error_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a
    from gateway.activity_status import watch_session_work

    a.record_unit("sess-e", "lab-x", now=100.0)
    adapter = _Adapter(fail=True)
    asyncio.run(watch_session_work(
        "sess-e", adapter, "chat-1", interval=60, active_fn=lambda n: True,
        now_fn=lambda: 200.0, sleep_fn=lambda _s: None,
    ))


def test_watch_lifetime_bound(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a
    from gateway.activity_status import watch_session_work

    a.record_unit("sess-l", "lab-x", now=0.0)
    clock = {"t": 0.0}

    async def sleep_fn(_sec):
        clock["t"] += 1000.0

    adapter = _Adapter()
    asyncio.run(watch_session_work(
        "sess-l", adapter, "chat-1", interval=60, active_fn=lambda n: True,
        now_fn=lambda: clock["t"], sleep_fn=sleep_fn, max_lifetime_s=1500.0,
    ))
    assert len(adapter.sent) == 1
    assert len(adapter.edited) == 2
    assert adapter.edited[-1][2].startswith("\u23f3")


def test_activity_status_enabled_flag():
    from gateway.activity_status import activity_status_enabled

    class R:
        pass

    r = R()
    r.config = {"display": {"activity_status": True}}
    assert activity_status_enabled(r) is True
    r.config = {"display": {"activity_status": False}}
    assert activity_status_enabled(r) is False
    r.config = {}
    assert activity_status_enabled(r) is False
    r.config = None
    # no config -> reads the gateway config; must not raise
    assert activity_status_enabled(r) in (True, False)


def test_record_activity_unit_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import activity_status as a
    from tools.terminal_tool import _record_activity_unit

    cmd = ("systemd-run --user --unit=lab-hook --collect "
           "--property=StandardOutput=append:/tmp/h.log /bin/true")
    _record_activity_unit(cmd, "sess-h", '{"exit_code": 0}')
    assert [it["name"] for it in a.load("sess-h")] == ["lab-hook"]
    _record_activity_unit(cmd, "sess-h2", '{"exit_code": 1}')
    assert a.load("sess-h2") == []
    _record_activity_unit("ls", "sess-h", '{"exit_code": 0}')
    assert len(a.load("sess-h")) == 1


def test_spawn_helper_flag_and_work(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import types

    from agent import activity_status as a
    from gateway.run_turn import GatewayTurnMixin

    class _Res:
        success = True
        message_id = "m1"

    class _Ad:
        async def send(self, chat_id, text, metadata=None):
            return _Res()

        async def edit_message(self, chat_id, message_id, text):
            return _Res()

    class _Runner:
        def __init__(self, flag):
            self.config = {"display": {"activity_status": flag}}
            self.adapter = _Ad()

        def _delivery_adapter_for(self, source):
            return self.adapter

    source = types.SimpleNamespace(chat_id="chat-1", platform=None)
    turn_ctx = types.SimpleNamespace(_status_thread_metadata=None)

    async def run(flag, sid):
        r = _Runner(flag)
        GatewayTurnMixin._maybe_start_activity_status(r, source, sid, turn_ctx)
        tasks = getattr(r, "_activity_status_tasks", {})
        task = tasks.get(sid)
        if task is not None:
            await asyncio.sleep(0.05)
            if not task.done():
                task.cancel()
        return task

    import time

    a.record_unit("sess-on", "lab-on", now=time.time())
    t = asyncio.run(run(True, "sess-on"))
    assert t is not None
    assert asyncio.run(run(False, "sess-on")) is None
    assert asyncio.run(run(True, "sess-none")) is None
