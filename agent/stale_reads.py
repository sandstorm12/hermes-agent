"""Stale-read note (S3-60): a file read earlier in this conversation that changed on disk
since that read is named in a one-shot turn note, so the model re-reads it before reporting
or writing its value.

Deterministic, no LLM: scan the messages before the current user message for ``read_file``
tool calls (assistant ``tool_calls`` -> ``function.name == "read_file"``, JSON arguments ->
``path``), take the read's time from the matching ``role: tool`` row's ``timestamp`` (else
the assistant row's), and compare it with ``os.stat(path).st_mtime`` now. A file whose mtime
is later than its read is listed in the note; nothing changed -> no note.

S3-60b: the gateway replay history strips ``timestamp`` from tool-bearing rows
(gateway/run.py::_build_gateway_agent_history keeps it on user rows only), so the history
dicts on a resumed session carry no time for a read. When a read's timestamp is missing the
scan reads the session's stored rows (``stored_call_times``) for the call's time instead.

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


def _call_times_from_rows(rows: list[Any]) -> dict[str, float]:
    """call_id -> read timestamp from stored conversation rows (tool row first, else the
    assistant row that made the call)."""
    tool_ts: dict[str, float] = {}
    for m in rows:
        if isinstance(m, dict) and m.get("role") == "tool" and m.get("tool_call_id"):
            ts = _ts(m)
            if ts is not None:
                tool_ts.setdefault(str(m["tool_call_id"]), ts)
    out: dict[str, float] = {}
    for m in rows:
        for tc in _tool_calls(m):
            call_id = tc.get("id") or tc.get("call_id")
            if not call_id:
                continue
            cid = str(call_id)
            ts = tool_ts.get(cid)
            if ts is None:
                ts = _ts(m)
            if ts is not None:
                out.setdefault(cid, ts)
    return out


def stored_call_times(agent: Any) -> dict[str, float]:
    """call_id -> read timestamp from the session's stored rows.

    The gateway replay history strips ``timestamp`` from tool-bearing messages
    (gateway/run.py::_build_gateway_agent_history keeps it on user rows only), so on a
    resumed session the history dicts this scan sees carry no time for a read call — while
    the stored rows keep every row's timestamp. Tries the agent's storage handles in order:
    the writer interface, ``agent.persistence``, then ``agent._session_db``. Any failure
    returns {} and the scan keeps its messages-only behaviour.
    """
    sid = getattr(agent, "session_id", None)
    if not sid:
        return {}
    rows: list[Any] = []
    handles: list[Any] = []
    try:
        from agent.agent_init_session import agent_interface
        handles.append(agent_interface(agent))
    except Exception:
        pass
    handles.append(getattr(agent, "persistence", None))
    for handle in handles:
        if handle is None:
            continue
        try:
            from persistence.conversation.messages import ConversationRequest
            rows = [m.as_openai_message() for m in handle.messages.read_conversation(
                sid, ConversationRequest())]
        except Exception:
            rows = []
        if rows:
            break
    if not rows:
        getter = getattr(getattr(agent, "_session_db", None), "get_messages_as_conversation", None)
        if callable(getter):
            try:
                rows = getter(sid)
            except Exception:
                rows = []
    return _call_times_from_rows(rows)


def read_records(messages: list[Any], before_idx: int | None = None) -> list[tuple[str, float | None, str]]:
    """(path, read_ts, call_id) for every read_file call before ``before_idx`` (oldest first)."""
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
    out: list[tuple[str, float | None, str]] = []
    for m in messages[:end]:
        for tc in _tool_calls(m):
            path = _read_path(tc)
            if not path:
                continue
            call_id = tc.get("id") or tc.get("call_id")
            ts = result_ts.get(str(call_id)) if call_id else None
            if ts is None:
                ts = _ts(m)
            out.append((path, ts, str(call_id) if call_id else ""))
    return out


def changed_since_read(messages: list[Any], before_idx: int | None = None,
                       call_times: dict[str, float] | None = None) -> list[str]:
    """Files read earlier in the conversation whose mtime is later than the read time,
    most recent read first, deduped; a missing file is skipped. ``call_times`` supplies a
    read's timestamp when the message dict lost it (gateway replay strips timestamps off
    tool-bearing rows — see stored_call_times)."""
    seen: set[str] = set()
    changed: list[str] = []
    for path, ts, call_id in reversed(read_records(messages, before_idx)):
        if path in seen:
            continue
        seen.add(path)
        if ts is None and call_times and call_id:
            ts = call_times.get(call_id)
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
        records = read_records(messages, current_turn_user_idx)
        call_times = stored_call_times(agent) if any(ts is None for _, ts, _ in records) else None
        changed = changed_since_read(messages, current_turn_user_idx, call_times)
    except Exception:  # noqa: BLE001 - a broken scan never takes the turn down
        logger.debug("stale reads: scan failed", exc_info=True)
        return False
    if not changed:
        return False
    agent._stale_reads_note = build_note(changed)
    return bool(agent._stale_reads_note)
