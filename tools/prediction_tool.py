#!/usr/bin/env python3
"""Prediction ledger tool (S2-32): record a dated prediction with a probability, list open
predictions, resolve a due one with evidence, or read the calibration stats (Brier score).

Off unless ``agent.predictions: true``. The ledger is this profile's
``state/predictions.jsonl`` (``agent/predictions.py``). The session id comes from the
harness (``HERMES_SESSION_ID``), never from a tool argument.
"""

from __future__ import annotations

import json

from gateway.session_context import get_session_env
from tools.registry import registry, tool_error

from agent.predictions import add as _add, due as _due, load as _load, resolve as _resolve, stats as _stats


def prediction_tool(action: str, claim: str = "", p=None, due: str = "", id=None,
                    outcome: str = "", evidence: str = "", *, session_id: str | None = None,
                    path: str | None = None) -> str:
    """Run one prediction-ledger action; JSON result."""
    act = (action or "").strip().lower()
    sid = session_id if session_id is not None else get_session_env("HERMES_SESSION_ID", "")
    if act == "add":
        return json.dumps(_add(claim, p, due, session_id=sid, path=path), ensure_ascii=False)
    if act == "resolve":
        return json.dumps(_resolve(id, outcome, evidence, path=path), ensure_ascii=False)
    if act == "list":
        rows = _load(path)
        out = {"ok": True, "open": [r for r in rows if r.get("status") == "open"], "due": _due(rows)}
        return json.dumps(out, ensure_ascii=False)
    if act == "stats":
        return json.dumps({"ok": True, **_stats(_load(path))}, ensure_ascii=False)
    return tool_error("action must be 'add', 'list', 'resolve' or 'stats'.")


def check_prediction_requirements() -> bool:
    """``agent.predictions`` (default false): the tool is only offered when the ledger is on."""
    try:
        from hermes_cli.config import cfg_get, load_config_readonly
        return bool(cfg_get(load_config_readonly() or {}, "agent", "predictions", default=False))
    except Exception:
        return False


PREDICTION_SCHEMA = {
    "name": "prediction",
    "description": (
        "Keep a dated prediction ledger for yourself. action='add' records a checkable "
        "prediction with a probability p (0-1) and a due date (YYYY-MM-DD); action='list' "
        "shows open and due ones; action='resolve' scores one ('hit' or 'miss') with the "
        "evidence you checked — resolve only what you verified against real state; "
        "action='stats' returns your hit rate and Brier score. Due predictions come back as "
        "a note on later turns until they are resolved."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "list", "resolve", "stats"],
                "description": "'add', 'list', 'resolve' or 'stats'.",
            },
            "claim": {
                "type": "string",
                "description": "For action='add': one checkable line (what will be true/false by the due date).",
            },
            "p": {
                "type": "number",
                "description": "For action='add': your probability that the claim holds, 0 to 1.",
            },
            "due": {
                "type": "string",
                "description": "For action='add': the date it can be checked, YYYY-MM-DD.",
            },
            "id": {
                "type": "integer",
                "description": "For action='resolve': the prediction id from the due note or list.",
            },
            "outcome": {
                "type": "string",
                "enum": ["hit", "miss"],
                "description": "For action='resolve': 'hit' if the claim held, 'miss' if it did not.",
            },
            "evidence": {
                "type": "string",
                "description": "For action='resolve': what you checked (file, line, command output).",
            },
        },
        "required": ["action"],
    },
}


registry.register(
    name="prediction",
    toolset="predictions",
    schema=PREDICTION_SCHEMA,
    handler=lambda args, **kw: prediction_tool(
        args.get("action", ""), args.get("claim", ""), args.get("p"), args.get("due", ""),
        args.get("id"), args.get("outcome", ""), args.get("evidence", "")),
    check_fn=check_prediction_requirements,
    emoji="🎯",
)
