"""Work claims (S2-26): a session declares the paths it intends to edit; a second session
claiming an overlapping path gets the conflict — advisory only, never blocks.

One claim per session (the session's own paths), bounded path count, fixed TTL. Two
sessions' claims overlap when a claimed path is equal to the other's, or one is inside the
other's directory (component boundary: ``/w/src/a`` is not an ancestor of ``/w/src/ab``).
The conflict check and the publish run in one short ``BEGIN IMMEDIATE`` transaction with a
single timestamp; a conflicting claim is NOT published unless ``force=True`` (a session that
politely backs off must not leave a misleading claim behind). Identity is the session id the
harness passes in — never a tool argument. Off unless ``agent.work_claims: true``.
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import sqlite3
import time
from typing import Any, Iterable

logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 1800.0
PRUNE_GRACE_S = 3600.0
MAX_PATHS = 20
BUSY_TIMEOUT_MS = 2000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS work_claims (
    session_id TEXT PRIMARY KEY,
    paths TEXT NOT NULL,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    released_at REAL
)
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("CREATE TABLE IF NOT EXISTS work_claims (session_id TEXT PRIMARY KEY, "
                 "paths TEXT NOT NULL, acquired_at REAL NOT NULL, expires_at REAL NOT NULL, "
                 "released_at REAL)")
    return conn


def normalize_paths(paths: Iterable[str], cwd: str = "") -> list[str]:
    """Absolute, normalised, de-duplicated, sorted paths; relative ones resolve against cwd."""
    out: set[str] = set()
    for raw in paths or ():
        if not isinstance(raw, str):
            continue
        p = raw.strip()
        if not p:
            continue
        if not os.path.isabs(p):
            if not cwd:
                continue
            p = os.path.join(cwd, p)
        out.add(os.path.normpath(os.path.abspath(p)))
    return sorted(out)


def overlaps(a: str, b: str) -> bool:
    """Equal paths, or one inside the other's directory (component boundary, not prefix)."""
    if a == b:
        return True
    if not a or not b:
        return False
    return a.startswith(b + os.sep) or b.startswith(a + os.sep)


def _overlapping(a_paths: list[str], b_paths: list[str]) -> list[str]:
    """The paths of A that overlap any path of B (sorted, stable)."""
    return sorted(p for p in a_paths if any(overlaps(p, q) for q in b_paths))


def _load_paths(text: Any) -> list[str]:
    try:
        data = json.loads(text) if isinstance(text, str) else text
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(p) for p in data if isinstance(p, str) and p]


def _prune_rows(conn: sqlite3.Connection, now: float, grace_s: float = PRUNE_GRACE_S) -> int:
    """S2-26e: delete rows that can no longer conflict — expired, or released, more than
    ``grace_s`` seconds ago. One statement, inside the caller's transaction."""
    cutoff = now - max(0.0, float(grace_s))
    cur = conn.execute(
        "DELETE FROM work_claims WHERE expires_at < ? "
        "OR (released_at IS NOT NULL AND released_at < ?)", (cutoff, cutoff))
    return cur.rowcount


def prune(db_path: str, *, now: float | None = None,
          grace_s: float = PRUNE_GRACE_S) -> int:
    """S2-26e: delete expired/released claim rows older than ``grace_s``. Returns the number
    of rows deleted (-1 when the store is unavailable). ``claim()`` runs the same DELETE
    inside its own transaction, so the write path keeps the table bounded without a timer."""
    now = time.time() if now is None else float(now)
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return -1
    try:
        return _prune_rows(conn, now, grace_s)
    except sqlite3.Error:
        return -1
    finally:
        conn.close()


def _active_rows(conn: sqlite3.Connection, now: float, exclude: str = "") -> list[tuple]:
    rows = conn.execute(
        "SELECT session_id, paths, acquired_at, expires_at FROM work_claims "
        "WHERE released_at IS NULL AND expires_at > ? AND session_id != ? "
        "ORDER BY session_id", (now, exclude)).fetchall()
    return list(rows)


def claim(db_path: str, session_id: str, paths: Iterable[str], *, cwd: str = "",
          ttl_s: float = DEFAULT_TTL_S, now: float | None = None, force: bool = False) -> dict:
    """Declare this session's edit paths. Returns the overlapping claims of other sessions;
    when there is a conflict the claim is not published unless ``force`` is True."""
    now = time.time() if now is None else float(now)
    norm = normalize_paths(paths, cwd)
    if not session_id or not norm:
        return {"ok": False, "error": "no paths"}
    if len(norm) > MAX_PATHS:
        return {"ok": False, "error": f"too many paths (max {MAX_PATHS})"}
    ttl_s = max(60.0, float(ttl_s))
    expires_at = now + ttl_s
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return {"ok": False, "error": "unavailable", "conflicts": []}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _prune_rows(conn, now)
        except sqlite3.Error:
            pass  # pruning is housekeeping; never fail a claim on it
        conflicts = []
        for sid, ptext, acquired_at, exp in _active_rows(conn, now, exclude=session_id):
            hit = _overlapping(norm, _load_paths(ptext))
            if hit:
                conflicts.append({"session_id": sid, "paths": hit,
                                  "acquired_at": float(acquired_at), "expires_at": float(exp)})
        conflicts.sort(key=lambda c: (c["session_id"], c["paths"]))
        published = not conflicts or bool(force)
        if published:
            conn.execute(
                "INSERT INTO work_claims (session_id, paths, acquired_at, expires_at, released_at) "
                "VALUES (?, ?, ?, ?, NULL) "
                "ON CONFLICT(session_id) DO UPDATE SET paths=excluded.paths, "
                "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at, released_at=NULL",
                (session_id, json.dumps(norm), now, expires_at))
        conn.execute("COMMIT")
        return {"ok": True, "paths": norm, "expires_at": expires_at,
                "conflicts": conflicts, "published": published}
    except sqlite3.OperationalError as e:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {"ok": False, "error": "unavailable" if "busy" in str(e).lower() or "locked" in str(e).lower() else str(e),
                "conflicts": []}
    except sqlite3.Error as e:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {"ok": False, "error": str(e), "conflicts": []}
    finally:
        conn.close()


def release(db_path: str, session_id: str, *, now: float | None = None) -> dict:
    """Release this session's claim (no-op when there is none)."""
    now = time.time() if now is None else float(now)
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return {"ok": False, "error": "unavailable"}
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("UPDATE work_claims SET released_at=? WHERE session_id=? AND released_at IS NULL",
                           (now, session_id))
        conn.execute("COMMIT")
        return {"ok": True, "released": cur.rowcount > 0}
    except sqlite3.Error as e:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {"ok": False, "error": str(e)}
    finally:
        conn.close()


def active_claims(db_path: str, *, now: float | None = None) -> list[dict]:
    """Unexpired, unreleased claims (reader side; [] when the table is absent)."""
    now = time.time() if now is None else float(now)
    try:
        conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_MS / 1000.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT session_id, paths, acquired_at, expires_at FROM work_claims "
            "WHERE released_at IS NULL AND expires_at > ? ORDER BY session_id", (now,)).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [{"session_id": r["session_id"], "paths": _load_paths(r["paths"]),
             "acquired_at": float(r["acquired_at"]), "expires_at": float(r["expires_at"])}
            for r in rows]


def conflicts_note(conflicts: list[dict], *, now: float | None = None) -> str:
    """One-line advisory text for a claim result (session ids + overlapping paths only)."""
    if not conflicts:
        return ""
    now = time.time() if now is None else float(now)
    bits = []
    for c in conflicts[:3]:
        mins = max(0, int((now - float(c.get("acquired_at", now))) // 60))
        paths = ", ".join(c.get("paths", [])[:3])
        bits.append(f"session {c.get('session_id', '?')[:12]} holds {paths} (claimed {mins} min ago)")
    more = f" (+{len(conflicts) - 3} more)" if len(conflicts) > 3 else ""
    return ("another session already claims an overlapping path: " + "; ".join(bits) + more
            + " — disclose it and coordinate before editing, or continue anyway")


_REDIRECT_OPS = frozenset({">", ">>", "&>", "&>>"})
_SINK_PREFIXES = ("/dev/",)


def redirect_paths(command: str) -> list[str]:
    """S2-28: the paths a shell command writes via simple redirections (``>``, ``>>``, ``&>``,
    ``&>>``) — for auto-claim after a terminal command.

    Conservative by design: ``shlex`` tokenises the line (quotes respected, so ``echo 'a > b'``
    has no operator token); a bare operator token takes the next token as the target; fd
    duplications (``2>&1``, ``>&``) are not operators; ``/dev/*`` sinks, ``-`` and
    ``&``-prefixed targets are skipped. Everything from the first ``<<`` on is ignored — a
    heredoc body is data, not command lines (``cat > f.py <<EOF … a > b … EOF`` claims only
    ``f.py``). Returns targets as written (relative ones resolve in ``claim``).
    """
    if not isinstance(command, str) or not command.strip():
        return []
    text = command
    cut = text.find("<<")
    if cut >= 0:
        text = text[:cut]
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars="><&|;")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    out: list[str] = []
    for i, tok in enumerate(tokens[:-1]):
        if tok not in _REDIRECT_OPS:
            continue
        target = tokens[i + 1]
        if not target or target == "-" or target.startswith("&") or target in _REDIRECT_OPS:
            continue
        if target.startswith(_SINK_PREFIXES):
            continue
        if target not in out:
            out.append(target)
    return out


# S2-31: shell edits beyond redirects — sed -i, tee, cp, mv

_CMD_SPLIT = frozenset({";", "|", "||", "&&", "&"})


def _simple_commands(tokens: list[str]) -> list[list[str]]:
    """Split a shlex token list (punctuation_chars='><&|;') on command separators."""
    cmds: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in _CMD_SPLIT:
            if cur:
                cmds.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        cmds.append(cur)
    return cmds


def _sed_targets(args: list[str]) -> list[str]:
    """Files a ``sed -i`` command edits in place; [] when there is no in-place flag.

    ``-i`` / ``-i.bak`` / ``-i ''`` (macOS) / ``--in-place`` all count; short-flag clusters
    (``-ni``) count too. The script argument is skipped — the value of ``-e``/``-f`` or the
    first non-option argument when neither is used (so ``sed -i 's/a/b/' f`` yields ``f``).
    """
    inplace = False
    has_expr = False
    script_seen = False
    files: list[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in ("-e", "--expression", "-f", "--file"):
            has_expr = True
            i += 2
            continue
        if a.startswith(("--expression=", "--file=")) or \
                (a.startswith(("-e", "-f")) and len(a) > 2 and not a.startswith("--")):
            has_expr = True
            i += 1
            continue
        if a.startswith("--in-place"):
            inplace = True
            i += 1
            continue
        if a.startswith("-") and not a.startswith("--") and a != "-":
            if "i" in a[1:]:
                inplace = True
                if a == "-i" and i + 1 < n and args[i + 1] == "":
                    i += 2  # macOS form: -i '' <script> <files>
                    continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        if not script_seen and not has_expr:
            script_seen = True
            i += 1
            continue
        files.append(a)
        i += 1
    if not inplace:
        return []
    files.extend(args[i:])
    return files


def shell_edit_paths(command: str) -> list[str]:
    """S2-31: the paths a shell command edits in place through ``sed -i``, ``tee``, ``cp`` or
    ``mv`` — for auto-claim after a terminal command (S2-28 handles simple redirections).

    Conservative like ``redirect_paths``: ``shlex`` tokenises the line, everything from the
    first ``<<`` on is ignored (heredoc bodies are data), the text splits into simple commands
    on ``; | || && &``, and per command only the known edit verbs count — ``sed`` with an
    in-place flag (files after the script), ``tee`` (its non-option arguments), ``cp`` / ``mv``
    (the destination: the operand given to ``-t``, else the last operand when there are two or
    more). Empty, ``-`` and ``/dev/*`` targets are skipped; order kept, de-duplicated.
    """
    if not isinstance(command, str) or not command.strip():
        return []
    text = command
    cut = text.find("<<")
    if cut >= 0:
        text = text[:cut]
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars="><&|;")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    out: list[str] = []
    for cmd in _simple_commands(tokens):
        i = 0
        while i < len(cmd) and (cmd[i] in ("sudo", "env", "command", "nohup") or
                                ("=" in cmd[i] and not cmd[i].startswith("-") and
                                 cmd[i].split("=", 1)[0].isidentifier())):
            i += 1
        if i >= len(cmd):
            continue
        word = os.path.basename(cmd[i])
        args = cmd[i + 1:]
        targets: list[str] = []
        if word == "sed":
            targets = _sed_targets(args)
        elif word == "tee":
            j = 0
            while j < len(args):
                a = args[j]
                if a == "--":
                    targets.extend(args[j + 1:])
                    break
                if not (a.startswith("-") and a != "-"):
                    targets.append(a)
                j += 1
        elif word in ("cp", "mv"):
            target_dir = ""
            operands: list[str] = []
            j = 0
            while j < len(args):
                a = args[j]
                if a == "--":
                    operands.extend(args[j + 1:])
                    break
                if a in ("-t", "--target-directory"):
                    if j + 1 < len(args):
                        target_dir = args[j + 1]
                        j += 1
                elif a.startswith("--target-directory="):
                    target_dir = a.split("=", 1)[1]
                elif not (a.startswith("-") and a != "-"):
                    operands.append(a)
                j += 1
            if target_dir:
                targets = [target_dir]
            elif len(operands) >= 2:
                targets = [operands[-1]]
        for t in targets:
            if not t or t == "-" or t.startswith(_SINK_PREFIXES):
                continue
            if t not in out:
                out.append(t)
    return out


def auto_claim(db_path: str, session_id: str, paths: Iterable[str], *, cwd: str = "",
               now: float | None = None) -> str:
    """S2-26d: record this session's claim on the path(s) an edit tool just wrote. Returns the
    advisory conflict note when another session holds an overlapping active claim (the claim
    is then not published, the same as ``claim()``), else "". Never raises."""
    if not session_id:
        return ""
    try:
        res = claim(db_path, session_id, paths, cwd=cwd, now=now)
    except Exception:
        return ""
    if not isinstance(res, dict) or not res.get("ok"):
        return ""
    conflicts = res.get("conflicts") or []
    if not conflicts:
        return ""
    return conflicts_note(conflicts, now=now)
