"""S2-27: after a turn ends, show live status for background work the session launched.

Opt-in via ``display.activity_status: true`` (default off). The registry
(``agent/activity_status.py``) is written by the terminal tool when a command launches a
``systemd-run --user --unit=NAME`` unit. At turn end the gateway starts one watcher task
for the session (a later turn replaces it): every ``HERMES_ACTIVITY_STATUS_INTERVAL`` s
(default 180, min 30) it checks the registered units against ``systemctl --user is-active``;
while a unit is active it shows one status message (sent once, then edited in place); when
none is active it edits that message to a done line and exits. A tick spends no model turn.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Callable, Optional

from agent.activity_status import clear, done_text, load, status_text, unit_active

logger = logging.getLogger("gateway.run")

DEFAULT_INTERVAL_S = 180
MIN_INTERVAL_S = 30
MAX_LIFETIME_S = 6 * 3600.0


def activity_status_enabled(runner: Any = None) -> bool:
    """``display.activity_status`` (default false)."""
    try:
        cfg = getattr(runner, "config", None) if runner is not None else None
        if not isinstance(cfg, dict):
            from gateway.run import _load_gateway_config

            cfg = _load_gateway_config()
        from hermes_cli.config import cfg_get
        from utils import is_truthy_value

        return is_truthy_value(cfg_get(cfg, "display", "activity_status"), default=False)
    except Exception:
        return False


def status_interval_s(override: Optional[float] = None) -> float:
    if override is not None:
        val = float(override)
    else:
        try:
            val = float(os.environ.get("HERMES_ACTIVITY_STATUS_INTERVAL", "") or DEFAULT_INTERVAL_S)
        except ValueError:
            val = DEFAULT_INTERVAL_S
    return max(float(MIN_INTERVAL_S), val)


class StatusMessage:
    """One chat message: send the first time, edit in place afterwards."""

    def __init__(self, adapter: Any, chat_id: str, metadata: Any = None):
        self.adapter = adapter
        self.chat_id = chat_id
        self.metadata = metadata
        self.message_id: Optional[str] = None

    async def show(self, text: str) -> bool:
        if not text:
            return False
        if self.message_id:
            try:
                res = await self.adapter.edit_message(self.chat_id, self.message_id, text)
                if getattr(res, "success", False):
                    return True
            except Exception as e:
                logger.debug("activity status edit failed: %s", e)
        try:
            res = await self.adapter.send(self.chat_id, text, metadata=self.metadata)
        except Exception as e:
            logger.debug("activity status send failed: %s", e)
            return False
        ok = bool(getattr(res, "success", False))
        if ok and getattr(res, "message_id", None):
            self.message_id = str(res.message_id)
        return ok


async def watch_session_work(
    session_id: str,
    adapter: Any,
    chat_id: str,
    *,
    metadata: Any = None,
    interval: Optional[float] = None,
    active_fn: Optional[Callable[[str], bool]] = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    max_lifetime_s: float = MAX_LIFETIME_S,
) -> None:
    """Watch one session's registered units; edit one status message; done line; exit."""
    active_fn = active_fn or unit_active
    interval = status_interval_s(interval)
    started = now_fn()
    msg = StatusMessage(adapter, chat_id, metadata)
    shown: list[dict] = []
    try:
        while True:
            items = load(session_id, now_fn())
            kept = [it for it in items if active_fn(str(it.get("name") or ""))]
            if not kept:
                if shown:
                    await msg.show(done_text(items or shown, now_fn()))
                clear(session_id)
                return
            shown = kept
            await msg.show(status_text(kept, now_fn()))
            if now_fn() - started >= max_lifetime_s:
                return
            await sleep_fn(interval)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # a status watcher must never take the gateway down
        logger.debug("activity status watcher stopped: %s", e)
