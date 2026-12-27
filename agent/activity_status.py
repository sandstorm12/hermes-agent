"""Activity status (S2-27): a per-session registry of background work launched from a
session, so the gateway can show a live status line in the chat after the turn ended.

The terminal tool records a ``systemd-run --user --unit=NAME`` launch (the unit name and the
``append:<path>`` log target when the command names one). The gateway watcher
(``gateway/activity_status.py``) reads the record after a turn: while a unit is active it
edits one status message every N seconds; when none is active it edits it to a done line.

Advisory and self-expiring: entries older than ``MAX_AGE_S`` are dropped on load; a state
file that cannot be read is treated as empty. The registry write is cheap and unconditional;
the chat watcher is off unless ``display.activity_status: true``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

MAX_AGE_S = 6 * 3600.0
MAX_ITEMS = 10
ACTIVE_STATES = ("active", "activating", "deactivating")

_NAME_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
_SYSTEMD_RUN_RE = re.compile(r"\bsystemd-run\b")
_UNIT_ARG_RE = re.compile(r"(?:--unit|-u)(?:=|\s+)([A-Za-z0-9_.@:-]+)")
_APPEND_LOG_RE = re.compile(r"append:([^\s'\"|;&)]+)")
_PROGRESS_RE = re.compile(r"([0-9]+/[0-9]+)\s*\[")


def parse_unit_launch(command: str) -> Optional[dict[str, str]]:
    """``{"name": ..., "log": ...}`` when *command* runs ``systemd-run`` with a unit name.

    ``log`` is the ``append:<path>`` target of ``StandardOutput=`` when the command names
    one (else ""). Returns None for any command that is not a systemd-run unit launch.
    """
    if not command or not isinstance(command, str) or not _SYSTEMD_RUN_RE.search(command):
        return None
    m = _UNIT_ARG_RE.search(command)
    if not m:
        return None
    name = m.group(1).rstrip(".")
    if name.endswith(".service"):
        name = name[: -len(".service")]
    if not _NAME_RE.match(name):
        return None
    lm = _APPEND_LOG_RE.search(command)
    return {"name": name, "log": lm.group(1) if lm else ""}


def _state_dir() -> str:
    try:
        from hermes_constants import get_hermes_home

        base = get_hermes_home()
    except Exception:
        base = os.path.expanduser("~/.hermes")
    return os.path.join(str(base), "state", "activity")


def _path(session_id: str) -> str:
    key = hashlib.sha1((session_id or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(_state_dir(), key + ".json")


def _read_raw(session_id: str) -> list[dict]:
    try:
        with open(_path(session_id), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict) and it.get("name")]


def _write_raw(session_id: str, items: list[dict]) -> None:
    path = _path(session_id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not items:
            if os.path.exists(path):
                os.unlink(path)
            return
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"session_id": session_id, "items": items}, fh)
        os.replace(tmp, path)
    except Exception as e:  # advisory state: never break a turn over it
        logger.debug("activity_status write failed: %s", e)


def record_unit(session_id: str, name: str, *, log: str = "", label: str = "",
                now: float | None = None) -> bool:
    """Record a launched unit for *session_id* (dedup by name; newest MAX_ITEMS kept)."""
    if not session_id or not name or not _NAME_RE.match(str(name)):
        return False
    now = time.time() if now is None else float(now)
    items = _read_raw(session_id)
    items = [it for it in items if it.get("name") != name]
    items.append({"kind": "unit", "name": name, "log": log or "", "label": label or "",
                  "started_at": now})
    items = sorted(items, key=lambda it: float(it.get("started_at") or 0.0))[-MAX_ITEMS:]
    _write_raw(session_id, items)
    return True


def load(session_id: str, now: float | None = None) -> list[dict]:
    """Live-enough items for *session_id*: entries older than MAX_AGE_S are dropped."""
    now = time.time() if now is None else float(now)
    items = _read_raw(session_id)
    kept = [it for it in items if now - float(it.get("started_at") or 0.0) <= MAX_AGE_S]
    return sorted(kept, key=lambda it: float(it.get("started_at") or 0.0))


def clear(session_id: str) -> None:
    _write_raw(session_id, [])


def unit_active(name: str) -> bool:
    """True when the user unit is running (or starting/stopping)."""
    try:
        p = subprocess.run(["systemctl", "--user", "is-active", str(name)],
                           capture_output=True, text=True, timeout=5)
        return p.stdout.strip() in ACTIVE_STATES
    except Exception:
        return False


def prune(session_id: str, active_fn: Optional[Callable[[str], bool]] = None,
          now: float | None = None) -> list[dict]:
    """Keep only the items whose unit is still active; rewrite the file; return them."""
    active_fn = active_fn or unit_active
    items = load(session_id, now)
    kept = [it for it in items if active_fn(it.get("name", ""))]
    if len(kept) != len(_read_raw(session_id)):
        _write_raw(session_id, kept)
    return kept


def progress_from_log(path: str, max_bytes: int = 4096) -> str:
    """The last tqdm-style ``N/M`` progress token in the tail of *path*, else ""."""
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            text = fh.read().decode("utf-8", "ignore").replace("\r", "\n")
    except Exception:
        return ""
    for line in reversed(text.split("\n")):
        m = _PROGRESS_RE.search(line)
        if m:
            return m.group(1)
    return ""


def _started_at(it: dict, now: float) -> float:
    val = it.get("started_at")
    return now if val is None else float(val)


def status_text(items: Iterable[dict], now: float | None = None) -> str:
    """One chat line: ``⏳ lab-x · 12m · 12/34`` (or ``⏳ 2 jobs: a · 3m | b · 1m``)."""
    now = time.time() if now is None else float(now)
    parts = []
    for it in items:
        name = str(it.get("name") or "?")
        started = _started_at(it, now)
        mins = max(0, int((now - started) // 60))
        seg = f"{name} · {mins}m"
        prog = progress_from_log(str(it.get("log") or "")) or str(it.get("progress") or "")
        if prog:
            seg += f" · {prog}"
        parts.append(seg)
    if not parts:
        return ""
    if len(parts) == 1:
        return "⏳ " + parts[0]
    return f"⏳ {len(parts)} jobs: " + " | ".join(parts)


def done_text(items: Iterable[dict], now: float | None = None) -> str:
    """One chat line for a finished set: ``✅ lab-x done · 18m``."""
    now = time.time() if now is None else float(now)
    parts = []
    for it in items:
        name = str(it.get("name") or "?")
        started = _started_at(it, now)
        mins = max(0, int((now - started) // 60))
        parts.append(f"{name} done · {mins}m")
    if not parts:
        return ""
    if len(parts) == 1:
        return "✅ " + parts[0]
    return f"✅ {len(parts)} jobs done: " + " | ".join(parts)
