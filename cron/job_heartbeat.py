"""Long-job heartbeat (S1-13): a job names a pulse file its long work writes; the stall detector
flags the job when the file's mtime is older than ``heartbeat_max_age_s``.

Fields (validated, both or neither): ``heartbeat_path`` (absolute path to the pulse file) and
``heartbeat_max_age_s`` (integer >= 30). The writer is the long work itself (touch/write the
file); the reader is ``cron.stall_detector.sweep`` (kind 'heartbeat').
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Optional

MIN_HEARTBEAT_MAX_AGE_S = 30


def normalize_heartbeat_path(value: Any) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError("heartbeat_path must be an absolute path")
    text = os.path.expanduser(text)
    if not os.path.isabs(text):
        raise ValueError(f"heartbeat_path must be an absolute path: {value!r}")
    return os.path.normpath(text)


def normalize_heartbeat_max_age(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"heartbeat_max_age_s must be an integer >= {MIN_HEARTBEAT_MAX_AGE_S}")
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"heartbeat_max_age_s must be an integer >= {MIN_HEARTBEAT_MAX_AGE_S}") from None
    if seconds < MIN_HEARTBEAT_MAX_AGE_S:
        raise ValueError(f"heartbeat_max_age_s must be >= {MIN_HEARTBEAT_MAX_AGE_S} seconds")
    return seconds


def _validate_pair(path: Any, max_age: Any) -> tuple[Optional[str], Optional[int]]:
    no_path = path in (None, "")
    no_age = max_age in (None, "")
    if no_path and no_age:
        return None, None
    if no_path or no_age:
        raise ValueError("heartbeat_path and heartbeat_max_age_s must be given together")
    return normalize_heartbeat_path(path), normalize_heartbeat_max_age(max_age)


def validate_heartbeat_fields(path: Any, max_age: Any) -> tuple[Optional[str], Optional[int]]:
    """``(path, max_age)`` validated for create_job: both or neither."""
    return _validate_pair(path, max_age)


def apply_update(updated: dict[str, Any], updates: dict[str, Any]) -> None:
    """Heartbeat rules on a merged update record (in place): never stored half-set.

    Setting both stores the validated pair; clearing both removes them; a single field without
    the other on the merged record is a ValueError.
    """
    if "heartbeat_path" not in updates and "heartbeat_max_age_s" not in updates:
        return
    path, max_age = _validate_pair(updated.get("heartbeat_path"), updated.get("heartbeat_max_age_s"))
    if path is None:
        updated.pop("heartbeat_path", None)
        updated.pop("heartbeat_max_age_s", None)
    else:
        updated["heartbeat_path"] = path
        updated["heartbeat_max_age_s"] = max_age


def heartbeat_age(job: dict[str, Any], now: datetime) -> Optional[tuple[float, datetime]]:
    """``(age_seconds, mtime)`` when the job's heartbeat file exists and is past its bound.

    None when the job has no heartbeat, the file is missing (nothing started yet), the bound is
    malformed, or the file is fresh.
    """
    path = job.get("heartbeat_path")
    if not path:
        return None
    try:
        max_age = float(job.get("heartbeat_max_age_s"))
    except (TypeError, ValueError):
        return None
    try:
        mtime = os.path.getmtime(str(path))
    except OSError:
        return None
    age = now.timestamp() - mtime
    if age >= max_age:
        return age, datetime.fromtimestamp(mtime, now.tzinfo)
    return None
