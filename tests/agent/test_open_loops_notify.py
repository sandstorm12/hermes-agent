"""Open-loops notify (S3-45, M2): eligibility, note builder, one-staging-a-day throttle and
the turn-note staging flag."""
import datetime as dt

import agent.open_loops_notify as ol


def _rec(i, **kw):
    base = {
        "id": f"ol-{i}", "status": "proposed", "label": "useful", "kind": "promise",
        "due": None, "next_action": f"do thing {i}",
    }
    base.update(kw)
    return base


def test_eligible_requires_useful_label_drops_closed_future_and_empty():
    rows = [
        _rec(1, label="useful", due="2026-12-30"),
        _rec(2, label="annoying", due="2026-12-30"),
        _rec(3, status="done", due="2026-12-30"),
        _rec(4, due="2026-12-31"),
        _rec(5, next_action="", proposed_action=""),
        _rec(6, label="wrong_timing", due=None),
        _rec(7, label=None, due="2026-12-30"),
        _rec(8, label="", due="2026-12-30"),
    ]
    got = [r["id"] for r in ol.eligible(rows, "2026-12-30")]
    assert got == ["ol-1"], got


def test_eligible_whitelist_only_useful_even_when_due_today():
    rows = [
        _rec(1, label="useful", due="2026-12-30"),
        _rec(2, label="wrong_timing", due="2026-12-30"),
        _rec(3, label=None, due="2026-12-30"),
        _rec(4, label="annoying", due="2026-12-30"),
        _rec(5, label="useful", due=None),
    ]
    got = [r["id"] for r in ol.eligible(rows, "2026-12-30")]
    assert got == ["ol-1", "ol-5"], got
    assert "ol-3" not in got and ol.build_note([rows[2]], "2026-12-30") == ""
    assert ol.build_note([rows[1]], "2026-12-30") == ""


def test_eligible_orders_due_first_then_id():
    rows = [
        _rec(3, due=None),
        _rec(2, due="2026-12-28"),
        _rec(1, due="2026-12-30"),
        _rec(4, due="2026-12-29"),
    ]
    got = [r["id"] for r in ol.eligible(rows, "2026-12-30")]
    assert got == ["ol-2", "ol-4", "ol-1", "ol-3"], got


def test_build_note_lists_items_with_policy_and_quiet_turn_rule():
    rows = [
        _rec(1, due="2026-12-30", next_action="Send the revised workshop invoice to the lab office"),
        _rec(2, label="annoying", next_action="Write split_probe.py"),
    ]
    note = ol.build_note(rows, "2026-12-30")
    assert "1 open loop(s) ready to propose" in note
    assert "Send the revised workshop invoice" in note
    assert "due 2026-12-30" in note
    assert "split_probe" not in note
    assert "quiet turn" in note.lower() and "ONE line" in note
    assert "batch" in note and "mid-day" in note
    assert "do not act" in note
    assert len(note) <= ol.MAX_NOTE_CHARS
    assert ol.build_note([], "2026-12-30") == ""
    assert ol.build_note([_rec(1, label="annoying")], "2026-12-30") == ""


def test_build_note_caps_items_and_length():
    rows = [_rec(i, due="2026-12-20", next_action="x" * 300) for i in range(1, 8)]
    note = ol.build_note(rows, "2026-12-30")
    assert "7 open loop(s)" in note
    assert len(note) <= ol.MAX_NOTE_CHARS
    assert "- x" in note
    assert "more in the registry" in note


def test_load_tolerates_corrupt_lines_and_missing_file(tmp_path):
    p = str(tmp_path / "loops.jsonl")
    assert ol.load(p) == []
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("{not json}\n")
        fh.write('{"id": "ol-7", "status": "proposed", "next_action": "x"}\n')
    rows = ol.load(p)
    assert len(rows) == 1 and rows[0]["id"] == "ol-7"


def test_staged_today_matches_day_or_ts_prefix():
    log = [{"day": "2026-12-30", "ids": ["ol-1"]}]
    assert ol.staged_today(log, "2026-12-30") is True
    assert ol.staged_today(log, "2026-12-31") is False
    assert ol.staged_today([{"ts": "2026-12-30T09:00:00"}], "2026-12-30") is True
    assert ol.staged_today([], "2026-12-30") is False


def test_stage_respects_flag_and_writes_one_log_row_a_day(tmp_path):
    reg = tmp_path / "loops.jsonl"
    reg.write_text('{"id": "ol-1", "status": "proposed", "label": "useful", "due": "2026-12-30", '
                   '"next_action": "Send the invoice"}\n', encoding="utf-8")

    class A:
        _open_loops_notify = False
        session_id = "s1"

    a = A()
    assert ol.stage_open_loops_note(a, today="2026-12-30", path=str(reg)) is False
    assert a._open_loops_note == ""
    assert ol.load_log(registry_path=str(reg)) == []

    a._open_loops_notify = True
    assert ol.stage_open_loops_note(a, today="2026-12-30", path=str(reg)) is True
    assert "Send the invoice" in a._open_loops_note
    log = ol.load_log(registry_path=str(reg))
    assert len(log) == 1 and log[0]["day"] == "2026-12-30" and log[0]["ids"] == ["ol-1"]
    assert log[0]["session_id"] == "s1" and log[0]["n"] == 1

    # same day: no second staging, no second log row
    assert ol.stage_open_loops_note(a, today="2026-12-30", path=str(reg)) is False
    assert a._open_loops_note == ""
    assert len(ol.load_log(registry_path=str(reg))) == 1

    # next day: stages again
    assert ol.stage_open_loops_note(a, today="2026-12-31", path=str(reg)) is True
    assert len(ol.load_log(registry_path=str(reg))) == 2
    assert dt.datetime.fromisoformat(ol.load_log(registry_path=str(reg))[0]["ts"])


def test_stage_with_no_eligible_loops_stages_nothing(tmp_path):
    reg = tmp_path / "loops.jsonl"
    reg.write_text('{"id": "ol-1", "status": "proposed", "label": "annoying", '
                   '"next_action": "x"}\n', encoding="utf-8")

    class A:
        _open_loops_notify = True
        session_id = ""

    a = A()
    assert ol.stage_open_loops_note(a, today="2026-12-30", path=str(reg)) is False
    assert a._open_loops_note == ""
    assert ol.load_log(registry_path=str(reg)) == []
