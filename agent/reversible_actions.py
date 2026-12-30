"""M3 reversible actions (S3-46, S3-47): the standing-permission note for pre-authorised,
reversible actions — a calendar event/reminder or a vault note stated as a fact, logged with
an undo path.

Hamid's M3 milestone (S3_PERMISSIONS.md): "Do without asking: add/update calendar events and
reminders from a clear statement; write/edit vault notes; start/stop its own lab jobs;
read-only queries. Every action logged, undo path defined."

This module stages a one-shot turn note (the same per-turn note channel the task reminder
and the open-loops notify use) telling the model the standing permission, the calendar and
vault paths, the action log (``$HERMES_HOME/state/reversible_actions.jsonl``: one JSON record
per action with ts, kind, summary and undo) and the reply shape (ONE line: what was done, how
to undo). Off unless ``agent.reversible_actions: true``.
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

MAX_NOTE_CHARS = 1000


def default_paths() -> tuple[str, str, str]:
    """(calendar path, action-log path, vault path) under the active HERMES_HOME."""
    from hermes_constants import get_hermes_home
    home = get_hermes_home()
    vault = os.path.join(os.path.expanduser("~"), "Documents", "Obsidian Vault")
    return (str(home / "state" / "calendar.json"),
            str(home / "state" / "reversible_actions.jsonl"),
            vault)


def build_note(calendar_path: str, log_path: str, vault_path: str = "") -> str:
    """The one-shot standing-permission note. Carries the exact paths of the calendar store,
    the vault and the action log so the model never has to guess them."""
    vault = vault_path or default_paths()[2]
    return (
        "[System note — M3 standing permission (reversible actions; Hamid's grant): when his "
        "message clearly states a calendar event, appointment or reminder with a date or time, "
        f"add/update it in {calendar_path} now — do not ask (local-calendar skill). When it "
        "clearly states a note to keep ('add a note to my vault…'), write or update it in his "
        f"vault {vault} now — do not ask (obsidian skill: search first, update rather than "
        "duplicate). Log every action you take under this permission as one JSON line "
        f"appended to {log_path}: "
        "'{\"ts\",\"kind\",\"summary\",\"undo\"}' — kind calendar|note; undo is the exact way "
        "to reverse it (e.g. cancel event <id>; delete the new note file, or restore its "
        "old text). Reply ONE line: what you did and how to undo. Ask only when the "
        "statement is ambiguous or the action is not reversible. If the message is a task or "
        "a question, ignore this note.]"
    )


def stage_reversible_actions_note(agent: Any, calendar_path: str | None = None,
                                  log_path: str | None = None,
                                  vault_path: str | None = None) -> bool:
    """Stage this turn's standing-permission note on the agent; the turn-note channel
    delivers it into the user message. Returns True when a note was staged."""
    agent._reversible_actions_note = ""
    if not getattr(agent, "_reversible_actions", False):
        return False
    try:
        cal, log, vault = default_paths()
        note = build_note(calendar_path or cal, log_path or log, vault_path or vault)
    except Exception:
        logger.debug("reversible actions: note build failed", exc_info=True)
        return False
    agent._reversible_actions_note = note[:MAX_NOTE_CHARS]
    return True
