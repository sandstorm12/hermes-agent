"""Scheduler stall detector (proposal change C).

A stalled job is one the scheduler should notice itself instead of leaving to out-of-tree
watchdogs: a job paused for ``cron.stall_pause_minutes`` (default 30) with no run in flight, or
an enabled scheduled job more than ``cron.stall_overdue_minutes`` (default 15) past its
``next_run_at`` with no run in flight. ``sweep()`` runs at the end of every tick under the tick
lock (cron/scheduler_tick.py) — after the tick's due scan/advance/dispatch, so a merely-due job
is never mistaken for overdue.

Auto-resume is allowed only for a pause the scheduler itself wrote and marked recoverable:
``paused_by_execution`` — the execution that paused its own job (cron/own_pause.py). Its normal
lift runs on ``cron.executions._after_terminal``; a crash (or a failing lift) between the
terminal ledger write and that hook, or a ledger row that is gone, leaves the job paused with the
marker pointing at an execution that is already over. The sweep lifts exactly that pause
identity through the same guard the unknown-receipt path uses (``_lift_pause``). A row still
claimed/running is left alone (the dead-owner sweep owns it), and an operator pause — no marker
— is never lifted: it is recorded on the job and notified once per episode.

Job fields: ``stall_detected_at``, ``stall_kind`` ('paused'|'overdue'|'heartbeat'),
``stall_notified_at``; cleared when the job is no longer stalled so a later episode notifies
again.

Heartbeat (S1-13, cron/job_heartbeat.py): a scheduled job may carry ``heartbeat_path`` +
``heartbeat_max_age_s``. When the file exists and its mtime is older than the bound, the job is
flagged kind 'heartbeat' (``stall_detected_at`` = the mtime instant) and notified once per
episode. This check is NOT gated on a live execution — the case it covers is a live run waiting
on long work that died. Overdue wins while it holds; paused rules keep their branch first.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_STALL_PAUSE_MINUTES = 30.0
DEFAULT_STALL_OVERDUE_MINUTES = 15.0
RECOVER_GRACE_SECONDS = 60.0
STALL_FIELDS = ("stall_detected_at", "stall_kind", "stall_notified_at")


def _threshold(config_key: str, default: float) -> float:
    """Minutes from ``cron.<config_key>``; a non-positive or unreadable value keeps the default."""
    from cron.jobs import _cron_config_number

    try:
        value = float(_cron_config_number(config_key, default, float))
    except Exception:
        return default
    return value if value > 0 else default


def _age_seconds(iso: Any, now: datetime) -> Optional[float]:
    from cron.jobs import _parse_aware

    at = _parse_aware(iso) if iso else None
    if at is None:
        return None
    try:
        return (now - at).total_seconds()
    except Exception:
        return None


def _execution_over(execution_id: str) -> bool:
    """True when the ledger row for *execution_id* is absent or no longer claimed/running."""
    from cron import executions

    try:
        row = executions.get_execution(execution_id)
    except Exception:
        return False
    return row is None or row.get("status") not in ("claimed", "running")


def _notice_text(job: dict[str, Any], kind: str, now: datetime) -> str:
    name = job.get("name") or job.get("id")
    if kind == "paused":
        age = _age_seconds(job.get("paused_at"), now) or 0.0
        reason = job.get("paused_reason")
        why = f" (reason: {reason})" if reason else ""
        return (f"⚠ Cron job '{name}' ({job.get('id')}) has been paused for {age / 60:.0f} min "
                f"with no run in flight{why}. It was not resumed: the pause is not the "
                f"scheduler's own. Resume it with `hermes cron resume {job.get('id')}` if it "
                f"should keep running.")
    if kind == "heartbeat":
        path = job.get("heartbeat_path")
        max_age = job.get("heartbeat_max_age_s")
        age = None
        try:
            age = now.timestamp() - os.path.getmtime(str(path))
        except OSError:
            pass
        seen = f", last write {age / 60:.0f} min ago" if age is not None else ""
        return (f"⚠ Cron job '{name}' ({job.get('id')}) heartbeat file {path} is stale{seen} "
                f"(bound {max_age} s): the long work it watches may have died.")
    overdue = _age_seconds(job.get("next_run_at"), now) or 0.0
    return (f"⚠ Cron job '{name}' ({job.get('id')}) is {overdue / 60:.0f} min past its next run "
            f"({job.get('next_run_at')}) with no run in flight.")


def _deliver_notice(job: dict[str, Any], kind: str, text: str) -> None:
    """Send one stall notice to the job's own delivery target (the scheduler's normal lane)."""
    from cron import scheduler

    error = scheduler._deliver_result(dict(job), text, for_failure=True)
    if error:
        logger.warning("Stall notice for job %s was not delivered: %s", job.get("id"), error)


def _flag_stall(job: dict[str, Any], kind: str, now: datetime,
                notify: Callable[[dict[str, Any], str, str], None],
                actions: list, detected_at: Optional[datetime] = None) -> None:
    """Record the stall on the job and notify once per episode (no repeat while flagged).

    ``detected_at`` is the evidence instant for the kind (a heartbeat flags the file's mtime)."""
    from cron.jobs import update_job

    job_id = job["id"]
    if (job.get("stall_detected_at") and job.get("stall_kind") == kind
            and job.get("stall_notified_at")):
        return
    text = _notice_text(job, kind, now)
    delivered = True
    try:
        notify(job, kind, text)
    except Exception:
        delivered = False
        logger.warning("Stall detector: notice for job %s failed", job_id, exc_info=True)
    update_job(job_id, {
        "stall_detected_at": (detected_at or now).isoformat(),
        "stall_kind": kind,
        "stall_notified_at": now.isoformat() if delivered else None,
    })
    actions.append({"job_id": job_id, "action": "notified" if delivered else "flagged", "kind": kind})
    logger.warning("Stall detector: job '%s' (%s) %s", job.get("name", job_id), job_id,
                   {"paused": "paused with no run in flight",
                    "heartbeat": "heartbeat file is stale"}.get(
                        kind, "is past its next run with no run in flight"))


def _check_heartbeat(job: dict[str, Any], now: datetime,
                     notify: Callable[[dict[str, Any], str, str], None],
                     actions: list) -> None:
    """Flag a stale heartbeat file (kind 'heartbeat'); clear when fresh, missing, or unset."""
    from cron.job_heartbeat import heartbeat_age

    stale = heartbeat_age(job, now)
    if stale is None:
        _clear_stall(job, actions)
        return
    _age, mtime = stale
    _flag_stall(job, "heartbeat", now, notify, actions, detected_at=mtime)


def _clear_stall(job: dict[str, Any], actions: list) -> None:
    from cron.jobs import update_job

    if any(job.get(key) for key in STALL_FIELDS):
        update_job(job["id"], {key: None for key in STALL_FIELDS})
        actions.append({"job_id": job["id"], "action": "cleared"})


def sweep(now: Optional[datetime] = None,
          notify: Optional[Callable[[dict[str, Any], str, str], None]] = None) -> list[dict]:
    """One stall-detector pass over the job store; returns the actions taken.

    ``now`` and ``notify`` are injectable for tests (the tick passes neither).
    """
    from cron import executions, jobs
    from cron.scheduler_authority import _lift_pause

    at = now or jobs._hermes_now()
    if notify is None:
        notify = _deliver_notice

    records = jobs.load_jobs()
    if not records:
        return []
    ids = [str(job.get("id") or "") for job in records if job.get("id")]
    limits: dict = {}

    def _limit(key: str, default: float) -> float:
        # Lazy: an idle tick with nothing stalled must not load config (#33612).
        if key not in limits:
            limits[key] = _threshold(key, default)
        return limits[key]
    try:
        live = executions.live_executions(ids) if ids else {}
    except Exception:
        logger.debug("Stall detector: live-execution lookup failed", exc_info=True)
        live = {}

    actions: list[dict] = []
    for raw in records:
        job_id = str(raw.get("id") or "")
        if not job_id:
            continue
        try:
            job = jobs._normalize_job_record(dict(raw))
            state = jobs.effective_job_state(job)
            if live.get(job_id):
                # A live execution suppresses paused/overdue staleness, never a dead heartbeat.
                if state == "paused" or state in ("completed", "error") or not job.get("enabled", True):
                    _clear_stall(job, actions)
                else:
                    _check_heartbeat(job, at, notify, actions)
                continue
            if state == "paused":
                age = _age_seconds(job.get("paused_at"), at)
                if age is None:
                    continue
                by_execution = job.get("paused_by_execution")
                if by_execution and age >= RECOVER_GRACE_SECONDS and _execution_over(str(by_execution)):
                    # The scheduler's own pause marker whose execution is already over: the
                    # terminal lift never ran. Lift exactly this pause identity.
                    pause = {"paused_at": job.get("paused_at"), "reason": job.get("paused_reason")}
                    try:
                        _lift_pause(job_id, pause)
                    except Exception:
                        logger.warning("Stall detector: lift failed for job %s", job_id, exc_info=True)
                        continue
                    after = jobs.get_job(job_id) or {}
                    if after.get("state") != "paused":
                        _clear_stall(after, actions)
                        actions.append({"job_id": job_id, "action": "lifted", "kind": "paused",
                                        "execution": str(by_execution)})
                        logger.info(
                            "Stall detector: lifted leftover own-pause of job '%s' (%s), "
                            "execution %s, paused %.0f min",
                            job.get("name", job_id), job_id, by_execution, age / 60)
                    continue
                if age >= RECOVER_GRACE_SECONDS and age >= _limit(
                        "stall_pause_minutes", DEFAULT_STALL_PAUSE_MINUTES) * 60:
                    _flag_stall(job, "paused", at, notify, actions)
                else:
                    _clear_stall(job, actions)
                continue
            if state in ("completed", "error") or not job.get("enabled", True):
                _clear_stall(job, actions)
                continue
            overdue = _age_seconds(job.get("next_run_at"), at)
            if (overdue is not None and overdue >= RECOVER_GRACE_SECONDS
                    and overdue >= _limit("stall_overdue_minutes", DEFAULT_STALL_OVERDUE_MINUTES) * 60):
                _flag_stall(job, "overdue", at, notify, actions)
            else:
                _check_heartbeat(job, at, notify, actions)
        except Exception:
            logger.warning("Stall detector: skipped job %s", job_id, exc_info=True)
    return actions
