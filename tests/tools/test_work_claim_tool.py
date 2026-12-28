"""Work-claim tool (S2-26): claim/release through the tool handler; identity from the harness
session id, never an argument; JSON result with conflict info."""
import json
import time

import tools.work_claim_tool as wt
import agent.work_claims as wc


def _db(tmp_path):
    return str(tmp_path / "state.db")


def _args(res):
    return json.loads(res)


def test_claim_publishes_and_reports_no_conflict(tmp_path):
    db = _db(tmp_path)
    out = _args(wt.work_claim_tool("claim", ["/w/src/a.py"], session_id="sess-a", cwd="/w",
                                   db_path=db))
    assert out["ok"] is True and out["published"] is True and out["conflicts"] == []
    assert out["paths"] == ["/w/src/a.py"]
    assert [c["session_id"] for c in wc.active_claims(db, now=__import__("time").time())] == ["sess-a"]


def test_claim_conflict_is_reported_not_published(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-other", ["/w/src/a.py"], now=time.time(), ttl_s=3600.0)
    res = wt.work_claim_tool("claim", ["/w/src/a.py"], session_id="sess-b", cwd="/w", db_path=db)
    out = _args(res)
    assert out["ok"] is True and out["published"] is False
    assert out["conflicts"] == [{"session_id": "sess-other", "paths": ["/w/src/a.py"]}]
    assert "sess-other" in out["note"] and "/w/src/a.py" in out["note"]


def test_relative_path_resolves_against_cwd(tmp_path):
    db = _db(tmp_path)
    out = _args(wt.work_claim_tool("claim", ["src/a.py"], session_id="sess-a", cwd="/w/proj",
                                   db_path=db))
    assert out["paths"] == ["/w/proj/src/a.py"]


def test_release_drops_the_claim(tmp_path):
    db = _db(tmp_path)
    wt.work_claim_tool("claim", ["/w/src/a.py"], session_id="sess-a", db_path=db)
    out = _args(wt.work_claim_tool("release", session_id="sess-a", db_path=db))
    assert out == {"ok": True, "released": True}
    out2 = _args(wt.work_claim_tool("release", session_id="sess-a", db_path=db))
    assert out2 == {"ok": True, "released": False}


def test_missing_session_or_paths_is_an_error(tmp_path):
    db = _db(tmp_path)
    r1 = wt.work_claim_tool("claim", ["/w/a.py"], session_id="", db_path=db)
    assert "error" in r1 or "No active session" in r1
    r2 = wt.work_claim_tool("claim", [], session_id="sess-a", db_path=db)
    assert "paths" in r2
    r3 = wt.work_claim_tool("bogus", ["/w/a.py"], session_id="sess-a", db_path=db)
    assert "claim' or 'release" in r3


def test_schema_shape_is_registered():
    sch = wt.WORK_CLAIM_SCHEMA
    assert sch["name"] == "work_claim"
    props = sch["parameters"]["properties"]
    assert props["action"]["enum"] == ["claim", "release"]
    assert "paths" in props and props["paths"]["type"] == "array"
    assert sch["parameters"]["required"] == ["action"]


def test_with_claim_note_attaches_only_to_successful_json():
    from tools.builtin.files import tool as ft
    out = ft._with_claim_note('{"success": true, "verified": true}', "another session claims a.py")
    assert json.loads(out)["work_claim_note"] == "another session claims a.py"
    assert json.loads(out)["success"] is True
    assert ft._with_claim_note('{"error": "x"}', "note") == '{"error": "x"}'
    assert ft._with_claim_note("plain", "note") == "plain\nnote"
    assert ft._with_claim_note("{}", "") == "{}"


def test_terminal_claim_hook_is_safe_and_gated(tmp_path):
    # S2-28: the terminal-redirect hook never raises; with claims off (fresh test home) it is a no-op
    import tools.terminal_tool as tt
    res = json.dumps({"output": "", "exit_code": 0, "error": None}, ensure_ascii=False)
    assert tt._claim_note_after_terminal("echo x >> /w/a.py", "sess-a", res) == res
    assert tt._claim_note_after_terminal("sed -i 's/a/b/' /w/a.py", "sess-a", res) == res
    assert tt._claim_note_after_terminal("echo x >> /w/a.py", "sess-a", None) is None
    assert tt._claim_note_after_terminal("ls -la", "sess-a", res) == res
    bad = json.dumps({"output": "boom", "exit_code": 2, "error": None})
    assert tt._claim_note_after_terminal("echo x >> /w/a.py", "sess-a", bad) == bad
    assert tt._claim_note_after_terminal("echo x >> /w/a.py", "sess-a", "not json") == "not json"
