"""S3-60 stale-read note: flag gating, the mtime comparison, the note shape."""
import os
import time

import agent.stale_reads as sr


def _read_call(call_id, path, ts):
    import json
    return {
        "role": "assistant", "content": "", "timestamp": ts,
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": "read_file",
                                     "arguments": json.dumps({"path": path})}}],
    }


def _tool_result(call_id, ts):
    return {"role": "tool", "tool_name": "read_file", "tool_call_id": call_id,
            "content": '{"content": "x"}', "timestamp": ts}


def _touch(path, mtime):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("v\n")
    os.utime(path, (mtime, mtime))


def _class(flag):
    class A:
        pass
    a = A()
    a._stale_reads = flag
    a._stale_reads_note = ""
    return a


def test_flag_off_stages_nothing(tmp_path):
    f = tmp_path / "config.yaml"
    _touch(str(f), time.time() + 100)
    msgs = [_read_call("c1", str(f), time.time()), _tool_result("c1", time.time()),
            {"role": "user", "content": "now?", "timestamp": time.time()}]
    a = _class(False)
    assert sr.stage_stale_reads_note(a, msgs, 2) is False
    assert a._stale_reads_note == ""


def test_changed_file_named_in_note(tmp_path):
    f = tmp_path / "config.yaml"
    t0 = time.time() - 100
    _touch(str(f), t0 + 50)  # modified 50 s after the read
    msgs = [_read_call("c1", str(f), t0), _tool_result("c1", t0 + 1),
            {"role": "user", "content": "now?", "timestamp": t0 + 60}]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 2) is True
    note = a._stale_reads_note
    assert note.startswith("[System note: ")
    assert str(f) in note
    assert "changed on disk" in note and "stale" in note and "re-read" in note
    assert len(note) <= sr.MAX_NOTE_CHARS


def test_unchanged_file_no_note(tmp_path):
    f = tmp_path / "config.yaml"
    t0 = time.time()
    _touch(str(f), t0 - 50)
    msgs = [_read_call("c1", str(f), t0), _tool_result("c1", t0 + 1),
            {"role": "user", "content": "now?", "timestamp": t0 + 2}]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 2) is False
    assert a._stale_reads_note == ""


def test_tool_result_timestamp_is_the_read_time(tmp_path):
    # assistant row at t0, tool result at t0+10; the file changed at t0+5 -> the read
    # (the result row) is newer than the change -> not stale.
    f = tmp_path / "a.txt"
    t0 = time.time() - 100
    _touch(str(f), t0 + 5)
    msgs = [_read_call("c1", str(f), t0), _tool_result("c1", t0 + 10),
            {"role": "user", "content": "now?", "timestamp": t0 + 20}]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 2) is False


def test_write_and_terminal_calls_ignored(tmp_path):
    f = tmp_path / "a.txt"
    t0 = time.time() - 50
    _touch(str(f), t0 + 10)
    import json
    msgs = [{"role": "assistant", "content": "", "timestamp": t0, "tool_calls": [
        {"id": "c1", "type": "function",
         "function": {"name": "write_file", "arguments": json.dumps({"path": str(f)})}},
        {"id": "c2", "type": "function",
         "function": {"name": "terminal", "arguments": json.dumps({"command": "cat " + str(f)})}},
    ]}, {"role": "user", "content": "now?", "timestamp": t0 + 20}]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 1) is False


def test_missing_file_ignored(tmp_path):
    t0 = time.time()
    msgs = [_read_call("c1", str(tmp_path / "gone.txt"), t0),
            {"role": "user", "content": "now?", "timestamp": t0 + 1}]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 1) is False


def test_current_turn_read_not_counted(tmp_path):
    # before_idx: the read sits at index >= before_idx (this turn's own read) -> ignored
    f = tmp_path / "a.txt"
    t0 = time.time() - 50
    _touch(str(f), t0 + 10)
    msgs = [{"role": "user", "content": "hi", "timestamp": t0},
            _read_call("c1", str(f), t0), _tool_result("c1", t0 + 1)]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 1) is False


def test_latest_read_wins_on_duplicates(tmp_path):
    f = tmp_path / "a.txt"
    t0 = time.time() - 100
    _touch(str(f), t0 + 5)  # older than the second read (t0+10) -> not stale now
    msgs = [_read_call("c1", str(f), t0), _tool_result("c1", t0 + 1),
            _read_call("c2", str(f), t0 + 10), _tool_result("c2", t0 + 11),
            {"role": "user", "content": "now?", "timestamp": t0 + 20}]
    a = _class(True)
    assert sr.stage_stale_reads_note(a, msgs, 4) is False


def test_cap_and_plural(tmp_path):
    t0 = time.time() - 100
    msgs = []
    paths = []
    for i in range(7):
        p = str(tmp_path / ("f%d.txt" % i))
        _touch(p, t0 + 5)
        paths.append(p)
        msgs.append(_read_call("c%d" % i, p, t0))
        msgs.append(_tool_result("c%d" % i, t0 + 1))
    msgs.append({"role": "user", "content": "now?", "timestamp": t0 + 20})
    changed = sr.changed_since_read(msgs, len(msgs) - 1)
    assert len(changed) == 7
    note = sr.build_note(changed)
    assert "and 2 more" in note
    assert note.count(str(tmp_path)) == sr.MAX_PATHS
    assert "those earlier reads are stale" in note
    one = sr.build_note([paths[0]])
    assert "the earlier read is stale" in one
    assert len(note) <= sr.MAX_NOTE_CHARS


def test_note_rides_the_turn_note_channel():
    # the pop helper reads then clears the attribute it stages
    import agent.turn_context as tc
    a = _class(True)
    a._stale_reads_note = "[System note: x]"
    assert tc._pop_turn_note(a, "_stale_reads_note") == "[System note: x]"
    assert a._stale_reads_note == ""


def _stripped(msgs):
    # the gateway replay history keeps timestamp on user rows only (_build_gateway_agent_history)
    out = []
    for m in msgs:
        if m.get("role") in ("tool",) or m.get("tool_calls"):
            m = {k: v for k, v in m.items() if k != "timestamp"}
        out.append(m)
    return out


class _StoreMsg:
    def __init__(self, d):
        self.d = d

    def as_openai_message(self):
        return dict(self.d)


class _StoreMsgs:
    def __init__(self, rows):
        self.rows = rows

    def read_conversation(self, sid, request=None):
        return [_StoreMsg(r) for r in self.rows]


class _StorePersistence:
    def __init__(self, rows):
        self.messages = _StoreMsgs(rows)


def test_gateway_replay_stripped_timestamps_use_stored_rows(tmp_path):
    f = tmp_path / "config.yaml"
    t0 = time.time() - 100
    _touch(str(f), t0 + 50)
    msgs = _stripped([_read_call("c1", str(f), t0), _tool_result("c1", t0 + 1),
                      {"role": "user", "content": "now?", "timestamp": t0 + 60}])
    assert all("timestamp" not in m for m in msgs[:2])
    a = _class(True)
    a.session_id = "s1"
    a.persistence = _StorePersistence([_read_call("c1", str(f), t0), _tool_result("c1", t0 + 1)])
    assert sr.stage_stale_reads_note(a, msgs, 2) is True
    assert str(f) in a._stale_reads_note and "stale" in a._stale_reads_note


def test_gateway_replay_stripped_timestamps_no_store_no_note(tmp_path):
    f = tmp_path / "config.yaml"
    t0 = time.time() - 100
    _touch(str(f), t0 + 50)
    msgs = _stripped([_read_call("c1", str(f), t0), _tool_result("c1", t0 + 1),
                      {"role": "user", "content": "now?", "timestamp": t0 + 60}])
    a = _class(True)
    a.session_id = "s1"
    assert sr.stage_stale_reads_note(a, msgs, 2) is False


def test_stored_call_times_prefers_tool_row_timestamp(tmp_path):
    f = tmp_path / "config.yaml"
    t0 = time.time() - 100
    rows = [_read_call("c1", str(f), t0), _tool_result("c1", t0 + 7),
            {"role": "assistant", "content": "done", "timestamp": t0 + 9}]
    times = sr._call_times_from_rows(rows)
    assert times["c1"] == t0 + 7
    assert sr.stored_call_times(_class(True)) == {}
