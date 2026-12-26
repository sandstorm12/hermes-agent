"""Loop-mode cron jobs (S1-12): a job that runs its next iteration soon after its last one ends.

A loop job (``loop: true``) is rescheduled ``loop_delay_s`` seconds (default 60, min 5) after a
terminal run instead of at its next cron slot — the schedule is only the between-chains cadence.
The chain keeps ONE session: after each run the fire's session id is stored as ``loop_session_id``
so the next iteration continues in the same transcript (``gateway.session_cron._create`` reuses it).

The chain ends when the final response carries a ``[DONE]`` line, when ``loop_iterations``
reaches ``loop_max_iterations``, or when the operator turns ``loop`` off / pauses the job (a
resume re-arms the loop after ``loop_delay_s``).

Fields: ``loop`` (bool), ``loop_delay_s`` (int, only with loop), ``loop_max_iterations`` (int >= 1,
optional, only with loop). Run state: ``loop_iterations`` (this chain's runs, cleared at its end)
and ``loop_session_id`` (the chain's session, cleared at its end).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

DEFAULT_LOOP_DELAY_S = 60
MIN_LOOP_DELAY_S = 5
DONE_MARKER = "[DONE]"

_LOOP_FIELDS = ("loop", "loop_delay_s", "loop_max_iterations", "loop_iterations", "loop_session_id")


def loop_delay_s(job: dict[str, Any]) -> int:
    """The job's loop delay in seconds (default 60, never below the minimum)."""
    raw = job.get("loop_delay_s")
    try:
        value = int(raw) if raw is not None else DEFAULT_LOOP_DELAY_S
    except (TypeError, ValueError):
        value = DEFAULT_LOOP_DELAY_S
    return max(value, MIN_LOOP_DELAY_S)


def normalize_loop_delay(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"loop_delay_s must be an integer >= {MIN_LOOP_DELAY_S} seconds")
    try:
        delay = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"loop_delay_s must be an integer >= {MIN_LOOP_DELAY_S} seconds") from None
    if delay < MIN_LOOP_DELAY_S:
        raise ValueError(f"loop_delay_s must be >= {MIN_LOOP_DELAY_S} seconds")
    return delay


def normalize_loop_max_iterations(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("loop_max_iterations must be an integer >= 1")
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise ValueError("loop_max_iterations must be an integer >= 1") from None
    if count < 1:
        raise ValueError("loop_max_iterations must be an integer >= 1")
    return count


def validate_loop_fields(loop: Any, delay: Any, max_iterations: Any, schedule_kind: Any) -> tuple:
    """``(loop, delay, max_iterations)`` validated for create_job: the delay/cap exist only with
    loop; a loop needs a recurring schedule (a one-shot retires after its one run)."""
    on = bool(loop)
    if not on:
        if delay is not None:
            raise ValueError("loop_delay_s is only valid when loop is true")
        if max_iterations is not None:
            raise ValueError("loop_max_iterations is only valid when loop is true")
        return False, None, None
    if schedule_kind == "once":
        raise ValueError("loop requires a recurring schedule (every N <unit> or a cron expression)")
    return True, (normalize_loop_delay(delay) if delay is not None else DEFAULT_LOOP_DELAY_S), \
        normalize_loop_max_iterations(max_iterations)


def apply_update(updated: dict[str, Any], updates: dict[str, Any]) -> None:
    """Loop rules on a merged update record (in place). Turning loop off clears the whole chain;
    turning it on defaults the delay; the delay/cap are refused without loop."""
    if "loop" in updates and not updates["loop"]:
        for key in _LOOP_FIELDS:
            updated.pop(key, None)
        return
    if not updated.get("loop"):
        if "loop_delay_s" in updates or "loop_max_iterations" in updates:
            raise ValueError("loop_delay_s / loop_max_iterations require loop: true")
        return
    if updated.get("loop_delay_s") is None:
        updated["loop_delay_s"] = DEFAULT_LOOP_DELAY_S
    else:
        updated["loop_delay_s"] = normalize_loop_delay(updated["loop_delay_s"])
    if updated.get("loop_max_iterations") is not None:
        updated["loop_max_iterations"] = normalize_loop_max_iterations(updated["loop_max_iterations"])
    if (updated.get("schedule") or {}).get("kind") == "once":
        raise ValueError("loop requires a recurring schedule (every N <unit> or a cron expression)")


def next_run_at(job: dict[str, Any], now: datetime) -> str:
    """``now + loop_delay_s`` as the stored ISO instant of the loop's next iteration."""
    return (now + timedelta(seconds=loop_delay_s(job))).isoformat()


def has_done_marker(final_response: Any) -> bool:
    """True when the final response ends with ``[DONE]`` or carries it on its own line."""
    text = str(final_response or "")
    if text.rstrip().endswith(DONE_MARKER):
        return True
    return any(line.strip() == DONE_MARKER for line in text.splitlines())


def end_chain(job: dict[str, Any]) -> None:
    """End the loop chain on *job* (in place): loop off, chain state cleared."""
    for key in _LOOP_FIELDS:
        job.pop(key, None)
    job["loop"] = False


def apply_run_loop(job: dict[str, Any], *, run_session_id: Optional[str] = None,
                   loop_done: bool = False) -> bool:
    """After a non-manual run of a loop job: count this iteration, end the chain on the DONE
    marker or the iteration cap, else record the session the next iteration continues in.

    Returns True when the loop continues (``_advance_after_run`` then reschedules it after the
    loop delay unless the job is paused/disabled)."""
    if not job.get("loop"):
        return False
    iterations = int(job.get("loop_iterations") or 0) + 1
    job["loop_iterations"] = iterations
    cap = job.get("loop_max_iterations")
    if loop_done or (isinstance(cap, int) and cap > 0 and iterations >= cap):
        end_chain(job)
        return False
    if run_session_id:
        job["loop_session_id"] = str(run_session_id)
    return True


def resume_after_recovery(record: Optional[dict[str, Any]]) -> bool:
    """A loop job whose execution ended ``unknown`` (owner gone/wedged, admission unverified): put
    the next iteration at now + loop_delay_s so the chain resumes in its ``loop_session_id``, and
    drop the stale ``pending_slot`` (update_job pops it with next_run_at). A booked terminal run
    (``completed``/``failed``/``cancelled``) was already advanced by mark_job_run; an operator
    pause and a job that stopped looping are left alone. True when next_run_at was re-armed."""
    import logging

    if not isinstance(record, dict) or record.get("status") != "unknown":
        return False
    job_id = record.get("job_id")
    if not job_id:
        return False
    try:
        from cron.jobs import _parse_aware, get_job, update_job
        from hermes_time import now as _now

        job = get_job(str(job_id))
        if job is None or not job.get("loop"):
            return False
        if not job.get("enabled", True) or job.get("state") == "paused":
            return False
        now = _now()
        target = next_run_at(job, now)
        current = _parse_aware(job.get("next_run_at")) if job.get("next_run_at") else None
        if not job.get("pending_slot") and current is not None and current <= _parse_aware(target):
            return False  # already due no later than the loop delay (the own-pause lift set it)
        update_job(str(job_id), {"next_run_at": target})
        logging.getLogger(__name__).info(
            "Loop job '%s': execution %s ended unknown; next iteration at %s",
            job_id, record.get("id"), target)
        return True
    except Exception:
        logging.getLogger(__name__).warning(
            "Loop recovery re-arm failed for execution %s", record.get("id"), exc_info=True)
        return False
