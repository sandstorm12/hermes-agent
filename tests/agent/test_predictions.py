"""Prediction ledger (S2-32): add/resolve validation, due selection, Brier/band stats,
round-trip on disk, corrupt-line tolerance, due-note builder and staging."""
import datetime as dt

import agent.predictions as pr


def _path(tmp_path):
    return str(tmp_path / "predictions.jsonl")


def test_add_writes_one_open_record_with_incrementing_id(tmp_path):
    p = _path(tmp_path)
    a = pr.add("the build passes", 0.8, "2026-12-28", session_id="s1", path=p,
               now=dt.datetime(2026, 12, 27, 9, 0))
    assert a["ok"] is True
    rec = a["record"]
    assert rec["id"] == 1 and rec["claim"] == "the build passes" and rec["p"] == 0.8
    assert rec["due"] == "2026-12-28" and rec["status"] == "open"
    assert rec["session_id"] == "s1" and rec["resolved_at"] is None
    b = pr.add("it rains", 0.4, "2026-12-29", path=p)
    assert b["ok"] is True and b["record"]["id"] == 2
    rows = pr.load(p)
    assert [r["id"] for r in rows] == [1, 2]


def test_add_validation_rejects_bad_input(tmp_path):
    p = _path(tmp_path)
    assert pr.add("", 0.5, "2026-12-28", path=p)["ok"] is False
    assert pr.add("x", 1.5, "2026-12-28", path=p)["ok"] is False
    assert pr.add("x", -0.1, "2026-12-28", path=p)["ok"] is False
    assert pr.add("x", "abc", "2026-12-28", path=p)["ok"] is False
    assert pr.add("x", 0.5, "28-12-2026", path=p)["ok"] is False
    assert pr.add("x", 0.5, "", path=p)["ok"] is False
    assert pr.load(p) == []


def test_resolve_sets_outcome_evidence_and_scores_once(tmp_path):
    p = _path(tmp_path)
    pr.add("revenue is 42", 0.8, "2026-12-27", path=p)
    r = pr.resolve(1, "miss", "report.md says revenue 43", path=p,
                   now=dt.datetime(2026, 12, 27, 12, 0))
    assert r["ok"] is True and r["record"]["status"] == "miss"
    assert r["record"]["evidence"] == "report.md says revenue 43"
    assert r["record"]["resolved_at"] == "2026-12-27T12:00:00"
    again = pr.resolve(1, "hit", "changed my mind", path=p)
    assert again["ok"] is False and "already resolved" in again["error"]
    rows = pr.load(p)
    assert rows[0]["status"] == "miss" and rows[0]["evidence"] == "report.md says revenue 43"


def test_resolve_validation(tmp_path):
    p = _path(tmp_path)
    pr.add("a", 0.5, "2026-12-27", path=p)
    assert pr.resolve(1, "maybe", "seen", path=p)["ok"] is False
    assert pr.resolve(1, "hit", "", path=p)["ok"] is False
    assert pr.resolve(9, "hit", "seen", path=p)["ok"] is False
    assert pr.resolve("x", "hit", "seen", path=p)["ok"] is False
    assert pr.load(p)[0]["status"] == "open"


def test_due_selects_open_overdue_only_sorted(tmp_path):
    p = _path(tmp_path)
    pr.add("late", 0.5, "2026-12-26", path=p)
    pr.add("today", 0.5, "2026-12-27", path=p)
    pr.add("future", 0.5, "2026-12-28", path=p)
    pr.resolve(1, "hit", "checked", path=p)
    rows = pr.load(p)
    due = pr.due(rows, "2026-12-27")
    assert [r["id"] for r in due] == [2]
    assert [r["id"] for r in pr.due(rows, "2026-12-25")] == []
    assert [r["id"] for r in pr.due(rows, "2026-12-28")] == [2, 3]


def test_stats_hit_rate_brier_and_bands(tmp_path):
    p = _path(tmp_path)
    pr.add("a", 0.8, "2026-12-26", path=p)
    pr.add("b", 0.6, "2026-12-26", path=p)
    pr.add("c", 0.95, "2026-12-26", path=p)
    pr.add("open one", 0.7, "2026-12-30", path=p)
    pr.resolve(1, "hit", "checked", path=p)
    pr.resolve(2, "miss", "checked", path=p)
    pr.resolve(3, "hit", "checked", path=p)
    s = pr.stats(pr.load(p))
    assert s["n_total"] == 4 and s["n_open"] == 1 and s["n_resolved"] == 3
    assert s["hit_rate"] == 0.667
    # brier = ((0.8-1)^2 + (0.6-0)^2 + (0.95-1)^2) / 3 = (0.04 + 0.36 + 0.0025) / 3
    assert s["brier"] == round((0.04 + 0.36 + 0.0025) / 3, 4)
    bands = {b["band"]: b for b in s["by_band"]}
    assert bands["0.7-0.9"] == {"band": "0.7-0.9", "n": 1, "hit_rate": 1.0}
    assert bands["0.5-0.7"] == {"band": "0.5-0.7", "n": 1, "hit_rate": 0.0}
    assert bands["0.9-1.0"] == {"band": "0.9-1.0", "n": 1, "hit_rate": 1.0}


def test_stats_empty_and_open_only(tmp_path):
    p = _path(tmp_path)
    assert pr.stats([]) == {"n_total": 0, "n_open": 0, "n_resolved": 0}
    pr.add("a", 0.5, "2026-12-27", path=p)
    s = pr.stats(pr.load(p))
    assert s["n_open"] == 1 and s["n_resolved"] == 0 and "brier" not in s


def test_load_tolerates_corrupt_lines_and_missing_file(tmp_path):
    p = _path(tmp_path)
    assert pr.load(p) == []
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("{not json}\n")
        fh.write('{"id": 7, "claim": "x", "p": 0.5, "due": "2026-12-27", "status": "open"}\n')
    rows = pr.load(p)
    assert len(rows) == 1 and rows[0]["id"] == 7


def test_note_lists_due_and_skips_future():
    rows = [
        {"id": 1, "claim": "the report shows revenue 42", "p": 0.8, "due": "2026-12-27", "status": "open"},
        {"id": 2, "claim": "future thing", "p": 0.5, "due": "2026-12-30", "status": "open"},
        {"id": 3, "claim": "done thing", "p": 0.5, "due": "2026-12-27", "status": "hit"},
    ]
    note = pr.build_predictions_note(rows, "2026-12-27")
    assert "#1 [p=0.8] the report shows revenue 42 (due 2026-12-27)" in note
    assert "#2" not in note and "#3" not in note
    assert "prediction(action='resolve'" in note
    assert pr.build_predictions_note(rows, "2026-12-26") == ""


def test_note_caps_entries_and_clamps_long_claim():
    rows = [{"id": i, "claim": "x" * 300, "p": 0.5, "due": "2026-12-20", "status": "open"}
            for i in range(1, 8)]
    note = pr.build_predictions_note(rows, "2026-12-27")
    assert "7 prediction(s)" in note and "+3 more" in note
    assert len(note) <= pr.MAX_NOTE_CHARS
    assert "#1" in note and "#4" in note and "#5" not in note


def test_stage_predictions_note_respects_flag_and_due(monkeypatch):
    class A:
        _predictions = False
    a = A()
    assert pr.stage_predictions_note(a) is False and a._predictions_note == ""
    a._predictions = True
    monkeypatch.setattr(pr, "load", lambda path=None: [
        {"id": 4, "claim": "due now", "p": 0.7, "due": "2026-12-27", "status": "open"}])
    assert pr.stage_predictions_note(a, today="2026-12-27") is True
    assert "#4 [p=0.7] due now" in a._predictions_note
    monkeypatch.setattr(pr, "load", lambda path=None: [])
    assert pr.stage_predictions_note(a, today="2026-12-27") is False
    assert a._predictions_note == ""
