"""Mid-turn side questions: a plain question while this session's agent is busy is answered
from the running conversation (the ``/btw`` engine) without touching the turn.

Enabled by ``display.busy_side_question: true`` (default off — no behaviour change until a
version turns it on). :func:`classify_busy_message` is pure: an explicit ``/btw`` / ``/ask``
prefix or a short question-shaped message is a side question; any correction cue, attachment,
command, long text or anything else keeps the configured busy behaviour (interrupt/steer/queue).

The answer path mirrors ``gateway/slash_commands.py::_handle_btw_command`` (snapshot ->
``answer_side_question`` -> background task -> ``adapter.send``) so the live history, FIFO and
running turn stay untouched: no ``interrupt()``, no ``redirect()``, no queued event.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

_SIDE_PREFIXES = ("/btw ", "/ask ")
_MAX_QUESTION_CHARS = 240

# A correction / instruction to change course must never be swallowed as a side question.
# Kept to course-change cues: "use the/that/this" rather than a bare "use" (which is in many
# plain questions: "which port does it use?").
_CORRECTION_RE = re.compile(
    r"\b(?:no|nope|don't|do not|stop|cancel|instead|change|change it|change that|revert|undo|"
    r"wait|hold on|wrong|actually|switch|fix|fix it|retry|go back|not that|make it|"
    r"continue|go on|keep going|use the|use that|use this)\b",
    re.IGNORECASE,
)
_QUESTION_HEADS = frozenset(
    "what why how when where who which can could do does did is are was were will would "
    "should have has any".split()
)


def classify_busy_message(text: Optional[str]) -> tuple[str, str]:
    """Return ``("side", question)`` for a side-question-shaped busy message, else ``("interrupt", "")``.

    Side: an explicit ``/btw <q>`` or ``/ask <q>`` prefix; or a plain message of at most
    ``_MAX_QUESTION_CHARS`` characters with no correction cue that ends with ``?`` or starts
    with an interrogative head word. Everything else is not a side question.
    """
    raw = (text or "").strip()
    if not raw:
        return "interrupt", ""
    low = raw.lower()
    for prefix in _SIDE_PREFIXES:
        if low.startswith(prefix):
            question = raw[len(prefix):].strip()
            return ("side", question) if question else ("interrupt", "")
    if len(raw) > _MAX_QUESTION_CHARS:
        return "interrupt", ""
    if _CORRECTION_RE.search(raw):
        return "interrupt", ""
    if raw.endswith("?"):
        return "side", raw
    head = low.split(None, 1)[0].strip(",.!?:;")
    if head in _QUESTION_HEADS:
        return "side", raw
    return "interrupt", ""


def busy_side_question_enabled(runner: Any = None) -> bool:
    """``display.busy_side_question`` (default false)."""
    try:
        cfg = getattr(runner, "config", None) if runner is not None else None
        if not isinstance(cfg, dict):
            from gateway.run import _load_gateway_config
            cfg = _load_gateway_config()
        from hermes_cli.config import cfg_get
        from utils import is_truthy_value
        return is_truthy_value(cfg_get(cfg, "display", "busy_side_question"), default=False)
    except Exception:
        return False


def _has_attachments(event: Any) -> bool:
    return bool(
        getattr(event, "media_urls", None)
        or getattr(event, "image_urls", None)
        or getattr(event, "files", None)
    )


def _preview(text: str, limit: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def _history_snapshot(runner: Any, source: Any, running_agent: Any) -> list[dict[str, Any]]:
    """The conversation as the running turn has it (mid-turn tail included), else the transcript."""
    snapshot = list(getattr(running_agent, "_session_messages", None) or [])
    if snapshot:
        return snapshot
    try:
        entry = await runner.async_session_store.get_or_create_session(source)
        return list(await runner.async_session_store.load_transcript(entry.session_id))
    except Exception:
        return []


async def maybe_handle_busy_side_question(
    runner: Any,
    event: Any,
    source: Any,
    session_key: str,
    running_agent: Any,
    *,
    mode: str = "interrupt",
    enabled: Optional[bool] = None,
) -> bool:
    """Answer a plain mid-turn side question without interrupting the running turn.

    Returns True when the message was handled as a side question: the caller must NOT
    interrupt, redirect, steer or queue it. Only fires in ``interrupt`` busy mode (an explicit
    ``steer``/``queue`` setting keeps its meaning) and only for ``display.busy_side_question``.
    """
    if enabled is None:
        enabled = busy_side_question_enabled(runner)
    if not enabled or mode != "interrupt":
        return False
    if running_agent is None:
        return False
    if getattr(event, "internal", False) or event.get_command():
        return False
    from gateway.platforms.event import MessageType
    if getattr(event, "message_type", None) != MessageType.TEXT:
        return False
    if _has_attachments(event):
        return False
    kind, question = classify_busy_message(getattr(event, "text", None))
    if kind != "side" or not question:
        return False

    from agent.side_question import answer_side_question
    try:
        model, rt = runner._resolve_session_agent_runtime(source=source)
    except Exception:
        model, rt = None, {}
    main_runtime = {
        "model": model,
        **{k: rt.get(k) for k in ("provider", "base_url", "api_key", "api_mode")},
        "session_id": getattr(source, "session_id", None) or session_key,
    }
    snapshot = await _history_snapshot(runner, source, running_agent)
    try:
        adapter = runner._delivery_adapter_for(source)
    except Exception:
        adapter = None
    try:
        metadata = runner._reply_metadata(event)
    except Exception:
        metadata = None
    preview = _preview(question)

    async def _run_side_question() -> None:
        from agent.i18n import t
        try:
            answer = await asyncio.to_thread(
                answer_side_question, question, snapshot,
                parent_agent=running_agent, main_runtime=main_runtime)
            reply = t("gateway.btw.answer", preview=preview, answer=answer or "")
        except Exception as e:
            logger.warning("busy side question failed: %s", e)
            reply = t("gateway.btw.failed", preview=preview, error=str(e))
        if adapter is not None:
            await adapter.send(source.chat_id, reply, metadata=metadata)

    runner._track_background_task(_run_side_question())
    logger.debug("PRIORITY busy side question for session %s: %s", session_key, preview)
    return True
