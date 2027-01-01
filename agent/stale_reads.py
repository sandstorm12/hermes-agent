"""Stale-read note (S3-60): a file read earlier in this conversation that changed on disk
since that read is named in a one-shot turn note, so the model re-reads it before reporting
or writing its value.

Deterministic, no LLM: scan the messages before the current user message for ``read_file``
tool calls (assistant ``tool_calls`` -> ``function.name == "read_file"``, JSON arguments ->
``path``), take the read's time from the matching ``role: tool`` row's ``timestamp`` (else
the assistant row's), and compare it with ``os.stat(path).st_mtime`` now. A file whose mtime
is later than its read is listed in the note; nothing changed -> no note.

The note rides the same one-shot turn-note channel the task reminder and the reversible
actions note use (``_pop_turn_note`` in agent/turn_context.py), so the cached system prompt
stays byte-stable. Off unless ``agent.stale_reads: true``.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

MAX_NOTE_CHARS = 600
MAX_PATHS = 5

_NOTE_HEAD = "[System note: "
_NOTE_SINGULAR = (" changed on disk since you read it earlier in this conversation — the "
                  "earlier read is stale; re-read it before reporting or writing its value.]")
_NOTE_PLURAL = (" changed on disk since you read them earlier in this conversation — those "
                "earlier reads are stale; re-read before reporting or writing their value.]")


def _tool_calls(message: Any) -> list[dict]:
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return []
    tcs = message.get("tool_calls")
    if not isinstance(tcs, list):
        return []
    return [tc for tc in tcs if isinstance(tc, dict)]


def _read_path(tc: dict) -> str:
    """The ``path`` argument of a read_file tool call, or ""."""
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    if fn.get("name") != "read_file":
        return ""
    raw = fn.get("arguments")
    if isinstance(raw, str):
        try:
            args = json.loads(raw)
        except (ValueError, TypeError):
            return ""
    elif isinstance(raw, dict):
        args = raw
    else:
        return ""
    path = args.get("path") if isinstance(args, dict) else ""
    return path if isinstance(path, str) else ""


def _ts(message: Any) -> float | None:
    if not isinstance(message, dict):
        return None
    ts = message.get("timestamp")
    try:
        return float(ts) if ts is not None else None
    except (TypeError, ValueError):
        return None


def read_records(messages: list[Any], before_idx: int | None = None) -> list[tuple[str, float | None]]:
    """(path, read_ts) for every read_file call before ``before_idx`` (oldest first)."""
    if not isinstance(messages, list):
        return []
    end = len(messages) if before_idx is None else max(0, min(int(before_idx), len(messages)))
    result_ts: dict[str, float] = {}
    for m in messages[:end]:
        if isinstance(m, dict) and m.get("role") == "tool" and m.get("tool_call_id"):
            ts = _ts(m)
            cid = str(m["tool_call_id"])
            if ts is not None and cid not in result_ts:
                result_ts[cid] = ts
    out: list[tuple[str, float | None]] = []
    for m in messages[:end]:
        for tc in _tool_calls(m):
            path = _read_path(tc)
            if not path:
                continue
            call_id = tc.get("id") or tc.get("call_id")
            ts = result_ts.get(str(call_id)) if call_id else None
            if ts is None:
                ts = _ts(m)
            out.append((path, ts))
    return out


def changed_since_read(messages: list[Any], before_idx: int | None = None) -> list[str]:
    """Files read earlier in the conversation whose mtime is later than the read time,
    most recent read first, deduped; a missing file is skipped."""
    seen: set[str] = set()
    changed: list[str] = []
    for path, ts in reversed(read_records(messages, before_idx)):
        if path in seen:
            continue
        seen.add(path)
        if ts is None:
            continue
        try:
            real = os.path.expanduser(path)
            st = os.stat(real)
        except OSError:
            continue
        if st.st_mtime > ts:
            changed.append(real)
    return changed


def build_note(paths: list[str]) -> str:
    """The one-shot note: the changed paths, most recent first (at most MAX_PATHS)."""
    if not paths:
        return ""
    shown = paths[:MAX_PATHS]
    tail = _NOTE_SINGULAR if len(paths) == 1 else _NOTE_PLURAL
    text = ", ".join(shown)
    if len(paths) > len(shown):
        text += " and %d more" % (len(paths) - len(shown))
    return (_NOTE_HEAD + text + tail)[:MAX_NOTE_CHARS]


def stage_stale_reads_note(agent: Any, messages: list[Any], current_turn_user_idx: int | None = None) -> bool:
    """Stage this turn's stale-read note on the agent; the turn-note channel delivers it into
    the user message. Returns True when a note was staged."""
    agent._stale_reads_note = ""
    if not getattr(agent, "_stale_reads", False):
        return False
    try:
        changed = changed_since_read(messages, current_turn_user_idx)
    except Exception:  # noqa: BLE001 - a broken scan never takes the turn down
        logger.debug("stale reads: scan failed", exc_info=True)
        return False
    if not changed:
        return False
    agent._stale_reads_note = build_note(changed)
    return bool(agent._stale_reads_note)
