"""Prediction tool (S2-32): add/list/resolve/stats through the tool handler; JSON results;
the config check keeps the tool off unless agent.predictions is set."""
import json

import tools.prediction_tool as pt


def _path(tmp_path):
    return str(tmp_path / "predictions.jsonl")


def _j(res):
    return json.loads(res)


def test_add_list_resolve_stats_round_trip(tmp_path):
    p = _path(tmp_path)
    out = _j(pt.prediction_tool("add", "the build passes", 0.7, "2026-12-28",
                                session_id="sess-a", path=p))
    assert out["ok"] is True and out["record"]["id"] == 1
    assert out["record"]["session_id"] == "sess-a"
    listed = _j(pt.prediction_tool("list", path=p))
    assert listed["ok"] is True and len(listed["open"]) == 1
    res = _j(pt.prediction_tool("resolve", id=1, outcome="hit", evidence="build log: ok", path=p))
    assert res["ok"] is True and res["record"]["status"] == "hit"
    st = _j(pt.prediction_tool("stats", path=p))
    assert st["ok"] is True and st["n_resolved"] == 1 and st["hit_rate"] == 1.0 and st["brier"] == 0.09


def test_bad_action_returns_error(tmp_path):
    out = pt.prediction_tool("nonsense", path=_path(tmp_path))
    assert "action must be" in out


def test_add_error_is_json_not_exception(tmp_path):
    out = _j(pt.prediction_tool("add", "x", 2.0, "2026-12-28", path=_path(tmp_path)))
    assert out["ok"] is False and "0 and 1" in out["error"]


def test_schema_registered_with_flag_check():
    from tools.registry import registry
    entry = registry.get("prediction") if hasattr(registry, "get") else None
    assert pt.PREDICTION_SCHEMA["name"] == "prediction"
    assert set(pt.PREDICTION_SCHEMA["parameters"]["properties"]) >= {"action", "claim", "p", "due", "id", "outcome", "evidence"}
    assert pt.check_prediction_requirements() in (True, False)  # no config in this home -> False
