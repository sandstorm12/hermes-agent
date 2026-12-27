#!/usr/bin/env python3
"""Work-claim tool (S2-26): declare the paths this session intends to edit, or release them.

Advisory only — the claim store never blocks a write. Identity is the harness session id
(``HERMES_SESSION_ID``, never a tool argument); relative paths resolve against the agent's
cwd. The store lives in this profile's ``state.db`` (``agent/work_claims.py``). Off unless
``agent.work_claims: true``.
"""

from __future__ import annotations

import json
import os

from gateway.session_context import get_session_env
from hermes_constants import get_hermes_home
from tools.registry import registry, tool_error

from agent.work_claims import DEFAULT_TTL_S, claim as _claim, conflicts_note, release as _release


def _db_path() -> str:
    return str(get_hermes_home() / "state.db")


def _agent_cwd() -> str:
    try:
        from agent.runtime_cwd import resolve_context_cwd
        return str(resolve_context_cwd() or "")
    except Exception:
        return os.getcwd()


def work_claim_tool(action: str, paths=None, force: bool = False, *,
                    session_id: str | None = None, cwd: str | None = None,
                    db_path: str | None = None, ttl_s: float = DEFAULT_TTL_S) -> str:
    """Claim or release this session's edit paths; JSON result with any conflicting claims."""
    action = (action or "").strip().lower()
    sid = session_id if session_id is not None else get_session_env("HERMES_SESSION_ID", "")
    if not sid:
        return tool_error("No active session — work claims need a persisted conversation.")
    db = db_path or _db_path()
    if action == "release":
        res = _release(db, sid)
        out = {"ok": bool(res.get("ok")), "released": bool(res.get("released"))}
        if not res.get("ok"):
            out["error"] = res.get("error") or "unavailable"
        return json.dumps(out, ensure_ascii=False)
    if action != "claim":
        return tool_error("action must be 'claim' or 'release'.")
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not any(isinstance(p, str) and p.strip() for p in paths):
        return tool_error("paths must be a non-empty list of file or directory paths.")
    res = _claim(db, sid, paths, cwd=cwd if cwd is not None else _agent_cwd(),
                 ttl_s=ttl_s, force=bool(force))
    if not res.get("ok"):
        return tool_error(f"Work claim failed: {res.get('error', 'unavailable')}.")
    out = {"ok": True, "paths": res["paths"], "published": bool(res["published"]),
           "conflicts": [{"session_id": c.get("session_id", ""), "paths": c.get("paths", [])}
                         for c in res.get("conflicts", [])]}
    note = conflicts_note(res.get("conflicts", []))
    if note:
        out["note"] = note
    return json.dumps(out, ensure_ascii=False)


def check_work_claim_requirements() -> bool:
    """``agent.work_claims`` (default false): the tool is only offered when the store is on."""
    try:
        from hermes_cli.config import cfg_get, load_config_readonly
        return bool(cfg_get(load_config_readonly() or {}, "agent", "work_claims", default=False))
    except Exception:
        return False


WORK_CLAIM_SCHEMA = {
    "name": "work_claim",
    "description": (
        "Declare the file paths this session intends to edit (or release them) so another "
        "Hermes session working on the same profile learns of the overlap before it edits "
        "the same files. Call work_claim(action='claim', paths=[...]) once your intended "
        "edit set is known and before the first write — absolute paths, or paths relative "
        "to the current directory. The result lists any other active claim that overlaps: "
        "disclose that conflict to the user and coordinate before editing those paths; "
        "your claim is not stored while it conflicts. Use action='release' when the work "
        "is done or abandoned. Advisory only — it never blocks a write."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["claim", "release"],
                "description": "'claim' to declare edit paths, 'release' to drop this session's claim.",
            },
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For action='claim': the files or directories you intend to edit (max 20).",
            },
            "force": {
                "type": "boolean",
                "description": (
                    "For action='claim': store the claim even though another session holds "
                    "an overlapping path — only after you told the user about the conflict."
                ),
            },
        },
        "required": ["action"],
    },
}


registry.register(
    name="work_claim",
    toolset="work_claims",
    schema=WORK_CLAIM_SCHEMA,
    handler=lambda args, **kw: work_claim_tool(
        args.get("action", ""), args.get("paths"), bool(args.get("force", False))),
    check_fn=check_work_claim_requirements,
    emoji="🗂️",
)
