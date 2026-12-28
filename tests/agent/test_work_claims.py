"""Work claims (S2-26): claim/release, path overlap on component boundaries, expiry,
conflict returns without publishing by default, BEGIN IMMEDIATE check+publish."""
import sqlite3

import agent.work_claims as wc


def _db(tmp_path):
    return str(tmp_path / "state.db")


def test_conflict_is_returned_and_not_published_by_default(tmp_path):
    db = _db(tmp_path)
    a = wc.claim(db, "sess-a", ["/w/src/a.py"], now=1000.0)
    assert a["ok"] and a["conflicts"] == [] and a["published"] is True
    b = wc.claim(db, "sess-b", ["/w/src/a.py"], now=1010.0)
    assert b["ok"] and b["published"] is False
    assert len(b["conflicts"]) == 1
    assert b["conflicts"][0]["session_id"] == "sess-a"
    assert b["conflicts"][0]["paths"] == ["/w/src/a.py"]
    assert [c["session_id"] for c in wc.active_claims(db, now=1010.0)] == ["sess-a"]


def test_force_publishes_despite_conflict(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/src/a.py"], now=1000.0)
    b = wc.claim(db, "sess-b", ["/w/src/a.py"], now=1010.0, force=True)
    assert b["published"] is True and b["conflicts"]
    assert [c["session_id"] for c in wc.active_claims(db, now=1010.0)] == ["sess-a", "sess-b"]


def test_self_replacement_keeps_one_row(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/src/a.py"], now=1000.0)
    r = wc.claim(db, "sess-a", ["/w/src/b.py"], now=1010.0)
    assert r["ok"] and r["conflicts"] == []
    rows = wc.active_claims(db, now=1010.0)
    assert len(rows) == 1 and rows[0]["paths"] == ["/w/src/b.py"]


def test_expiry_boundary(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/src/a.py"], ttl_s=100.0, now=1000.0)
    assert len(wc.active_claims(db, now=1099.0)) == 1
    assert wc.active_claims(db, now=1100.0) == []
    b = wc.claim(db, "sess-b", ["/w/src/a.py"], now=1100.0)
    assert b["conflicts"] == [] and b["published"] is True


def test_release_stops_conflicts(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/src/a.py"], now=1000.0)
    assert wc.release(db, "sess-a", now=1005.0)["released"] is True
    b = wc.claim(db, "sess-b", ["/w/src/a.py"], now=1010.0)
    assert b["conflicts"] == [] and b["published"] is True
    assert wc.release(db, "sess-a", now=1011.0)["released"] is False


def test_component_boundary_not_prefix(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/src/a"], now=1000.0)
    assert wc.claim(db, "sess-b", ["/w/src/ab"], now=1010.0)["conflicts"] == []
    hit = wc.claim(db, "sess-c", ["/w/src/a/x.py"], now=1020.0)
    assert hit["conflicts"] and hit["conflicts"][0]["session_id"] == "sess-a"


def test_relative_path_resolves_against_claimant_cwd(tmp_path):
    db = _db(tmp_path)
    a = wc.claim(db, "sess-a", ["src/a.py"], cwd="/w/proj", now=1000.0)
    assert a["paths"] == ["/w/proj/src/a.py"]
    b = wc.claim(db, "sess-b", ["/w/proj/src/a.py"], now=1010.0)
    assert b["conflicts"] and b["conflicts"][0]["session_id"] == "sess-a"


def test_unrelated_paths_and_dedup(tmp_path):
    db = _db(tmp_path)
    a = wc.claim(db, "sess-a", ["/w/src/a.py", "/w/src/a.py", "/w/src/./a.py"], now=1000.0)
    assert a["paths"] == ["/w/src/a.py"]
    assert wc.claim(db, "sess-b", ["/w/other/z.py"], now=1010.0)["conflicts"] == []


def test_too_many_paths_refused(tmp_path):
    db = _db(tmp_path)
    r = wc.claim(db, "sess-a", [f"/w/f{i}.py" for i in range(wc.MAX_PATHS + 1)], now=1000.0)
    assert r["ok"] is False and "too many" in r["error"]


def test_no_table_reader_is_empty(tmp_path):
    assert wc.active_claims(_db(tmp_path), now=1000.0) == []


def test_conflict_rows_are_deterministically_sorted(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-z", ["/w/src/a.py"], now=1000.0)
    wc.claim(db, "sess-b", ["/w/src/a.py"], now=1000.0, force=True)
    r = wc.claim(db, "sess-c", ["/w/src/a.py"], now=1010.0)
    assert [c["session_id"] for c in r["conflicts"]] == ["sess-b", "sess-z"]


def test_conflicts_note_names_session_and_path(tmp_path):
    note = wc.conflicts_note(
        [{"session_id": "sess-abcdef123456", "paths": ["/w/src/a.py"], "acquired_at": 1000.0}],
        now=1060.0)
    assert "sess-abcdef1" in note and "/w/src/a.py" in note and "1 min ago" in note
    assert wc.conflicts_note([]) == ""


def test_auto_claim_publishes_without_conflict(tmp_path):
    db = _db(tmp_path)
    note = wc.auto_claim(db, "sess-a", ["/w/src/a.py"], cwd="/w", now=1000.0)
    assert note == ""
    assert [c["session_id"] for c in wc.active_claims(db, now=1000.0)] == ["sess-a"]


def test_auto_claim_conflict_returns_note_and_does_not_publish(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-other", ["/w/src/a.py"], now=1000.0)
    note = wc.auto_claim(db, "sess-b", ["/w/src/a.py"], cwd="/w", now=1010.0)
    assert "sess-other" in note and "/w/src/a.py" in note
    assert [c["session_id"] for c in wc.active_claims(db, now=1010.0)] == ["sess-other"]


def test_auto_claim_needs_session_and_tolerates_bad_db(tmp_path):
    assert wc.auto_claim(str(tmp_path / "state.db"), "", ["/w/a.py"], now=1000.0) == ""
    assert wc.auto_claim(str(tmp_path / "nope" / "x.db"), "s", ["/w/a.py"], now=1000.0) == ""


# S2-28: redirect_paths — shell redirection targets for auto-claim on a terminal command

def test_redirect_paths_simple_forms():
    assert wc.redirect_paths('echo "edited" >> /opt/data/work/foo.py') == ["/opt/data/work/foo.py"]
    assert wc.redirect_paths("echo hi >foo.py") == ["foo.py"]
    assert wc.redirect_paths("echo hi 2> err.txt") == ["err.txt"]
    assert wc.redirect_paths("printf x &> /w/all.log") == ["/w/all.log"]
    assert wc.redirect_paths("cmd >> /w/a.txt 2>> /w/b.txt") == ["/w/a.txt", "/w/b.txt"]
    assert wc.redirect_paths("echo x|sort>out.txt") == ["out.txt"]


def test_redirect_paths_ignores_non_writes_and_sinks():
    assert wc.redirect_paths("cmd 2>&1 | tee /w/log.txt") == []
    assert wc.redirect_paths("echo a > /dev/null") == []
    assert wc.redirect_paths("echo a > -") == []
    assert wc.redirect_paths("sed -i 's/a/b/' /w/f.py") == []
    assert wc.redirect_paths("ls -la") == []
    assert wc.redirect_paths("") == []


def test_redirect_paths_quotes_and_heredoc_bodies():
    # a quoted '>' is data, not an operator
    assert wc.redirect_paths("echo 'a > b' > /w/out.txt") == ["/w/out.txt"]
    # a heredoc body is data: `a > b` inside it must not become a target
    cmd = "cat > /w/c.py <<'EOF'\nif a > b:\n    pass\nEOF"
    assert wc.redirect_paths(cmd) == ["/w/c.py"]
    assert wc.redirect_paths("python3 - <<EOF\nprint(1 > 2)\nEOF") == []


def test_redirect_paths_dedups():
    assert wc.redirect_paths("echo a > /w/x.txt; echo b >> /w/x.txt") == ["/w/x.txt"]


# S2-26e: prune expired/released rows so the claim table stays bounded

def _row_count(db):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT COUNT(*) FROM work_claims").fetchone()[0]
    finally:
        con.close()


def test_prune_removes_only_rows_past_grace(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/a.py"], ttl_s=100.0, now=1000.0)   # expires 1100
    wc.claim(db, "sess-b", ["/w/b.py"], ttl_s=10000.0, now=1000.0)  # expires 11000
    assert wc.prune(db, now=1100.0 + 3599.0) == 0          # cutoff 1099: a still inside grace
    assert _row_count(db) == 2
    assert wc.prune(db, now=1100.0 + 3601.0) == 1          # cutoff 1101: a past grace
    assert [r["session_id"] for r in wc.active_claims(db, now=1000.0)] == ["sess-b"]
    con = sqlite3.connect(db)
    assert [r[0] for r in con.execute("SELECT session_id FROM work_claims")] == ["sess-b"]
    con.close()


def test_claim_prunes_expired_rows_inline(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/a.py"], ttl_s=100.0, now=1000.0)   # expires 1100
    r = wc.claim(db, "sess-b", ["/w/a.py"], ttl_s=1800.0, now=5000.0)  # cutoff 1400 -> prunes a
    assert r["ok"] and r["conflicts"] == [] and r["published"] is True
    assert _row_count(db) == 1
    assert [c["session_id"] for c in wc.active_claims(db, now=5000.0)] == ["sess-b"]


def test_claim_keeps_released_row_within_grace(tmp_path):
    db = _db(tmp_path)
    wc.claim(db, "sess-a", ["/w/a.py"], ttl_s=10000.0, now=1000.0)
    assert wc.release(db, "sess-a", now=1100.0)["released"] is True
    wc.claim(db, "sess-b", ["/w/b.py"], ttl_s=10000.0, now=1100.0 + 3599.0)  # cutoff 1099
    assert _row_count(db) == 2
    wc.claim(db, "sess-c", ["/w/c.py"], ttl_s=10000.0, now=1100.0 + 3601.0)  # cutoff 1101
    con = sqlite3.connect(db)
    ids = [r[0] for r in con.execute("SELECT session_id FROM work_claims ORDER BY session_id")]
    con.close()
    assert ids == ["sess-b", "sess-c"]


def test_prune_bad_db_returns_minus_one(tmp_path):
    assert wc.prune(str(tmp_path / "nope" / "state.db")) == -1


# S2-31: shell_edit_paths — sed -i / tee / cp / mv

def test_shell_edit_paths_sed():
    assert wc.shell_edit_paths("sed -i 's/draft/final/' /w/foo.py") == ["/w/foo.py"]
    assert wc.shell_edit_paths("sed -i.bak -e 's/a/b/' /w/foo.py") == ["/w/foo.py"]
    assert wc.shell_edit_paths("sed --in-place 's/a/b/' f.py") == ["f.py"]
    assert wc.shell_edit_paths("sed -ni 's/a/b/' f.py") == ["f.py"]
    assert wc.shell_edit_paths("sed -i '' 's/a/b/' f.py") == ["f.py"]
    assert wc.shell_edit_paths("sed 's/a/b/' f.py") == []
    assert wc.shell_edit_paths("sed -n 's/a/b/p' f.py") == []


def test_shell_edit_paths_tee_cp_mv():
    assert wc.shell_edit_paths("echo x | tee /w/log.txt") == ["/w/log.txt"]
    assert wc.shell_edit_paths("cmd | tee -a /w/a.txt /w/b.txt") == ["/w/a.txt", "/w/b.txt"]
    assert wc.shell_edit_paths("cp /w/a.py /w/b.py") == ["/w/b.py"]
    assert wc.shell_edit_paths("cp a1 a2 /w/dir") == ["/w/dir"]
    assert wc.shell_edit_paths("cp -t /w/dir a1 a2") == ["/w/dir"]
    assert wc.shell_edit_paths("mv /w/a.py /w/b.py") == ["/w/b.py"]
    assert wc.shell_edit_paths("mv /w/a.py /dev/null") == []
    assert wc.shell_edit_paths("cp /w/a.py -") == []


def test_shell_edit_paths_split_heredoc_and_sinks():
    assert wc.shell_edit_paths("cd /w && sed -i 's/a/b/' f.py && cp f.py g.py") == ["f.py", "g.py"]
    assert wc.shell_edit_paths("cat > /w/f.py <<'EOF'\nsed -i 's/a/b/' /w/g.py\nEOF") == []
    assert wc.shell_edit_paths("ls -la") == []
    assert wc.shell_edit_paths("") == []
    assert wc.shell_edit_paths("sed -i 's/a/b/' f.py; sed -i 's/b/c/' f.py") == ["f.py"]
