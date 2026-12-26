"""Own-pause lease: a run that pauses its own cron job never leaves it paused after the run ends.

A cron run may pause its own job (``hermes cron pause <id>`` from the run's terminal, or the
``cronjob`` tool) — the lab cycle does it around a docker suite run. When the run then ends
abnormally (iteration cap, interrupt, crash) the job would stay paused forever: a one-way pause.

This module closes that hole. The pause records the execution that asked for it
(``paused_by_execution`` on the job), and the terminal state of that execution lifts exactly
that pause (``lift_own_pause`` is called from the ledger's terminal writes in cron/executions.py).
A pause without ``by_execution`` — an operator's — clears the field, so an operator's newer
pause is never lifted by an older run's terminal state.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

JOB_ENV = "HERMES_CRON_JOB_ID"
EXECUTION_ENV = "HERMES_CRON_EXECUTION_ID"


def own_pause_execution_id(job_id: str) -> Optional[str]:
    """The execution id when the caller is a run of *job_id*, else None.

    Two sources: the terminal env bridged from the run scope's ContextVars
    (gateway.session_context._VAR_MAP → terminal_backends.local._inject_session_context_env), so
    a ``hermes cron pause`` subprocess knows which run it belongs to; and the in-process
    execution identity (cron.execution_identity), for a ``cronjob`` tool call inside the run's
    own turn. Anyone else — the user's CLI, another job — reads None.
    """
    job = str(job_id)
    if os.environ.get(JOB_ENV) == job:
        execution_id = (os.environ.get(EXECUTION_ENV) or "").strip()
        if execution_id:
            return execution_id
    try:
        from cron.execution_identity import current_cron_execution
        current = current_cron_execution()
    except Exception:
        current = None
    if current is not None and str(current.job_id) == job and current.execution_id:
        return str(current.execution_id)
    return None


def _inside_window(instant: Any, started: Any, finished: Any) -> bool:
    """Whether *instant* falls inside [*started*, *finished*] (all aware ISO strings)."""
    if not (instant and started and finished):
        return False
    try:
        from cron.jobs import _parse_aware
        at, lo, hi = _parse_aware(instant), _parse_aware(started), _parse_aware(finished)
    except Exception:
        return False
    return bool(at is not None and lo is not None and hi is not None and lo <= at <= hi)


def lift_own_pause(record: Optional[dict[str, Any]]) -> bool:
    """Lift the pause that *record*'s execution placed on its own job, now that it is terminal.

    Lifts only a pause this execution owns: the job is paused and either ``paused_by_execution``
    is this execution (the scheduler_authority identity guard resumes iff the pause is still
    exactly this one), or — a pause written by a process that lost the env — the marker is unset,
    the pause has no reason and its instant falls inside this execution's run window. Returns
    True when the job was resumed.
    """
    if not record:
        return False
    job_id, execution_id = record.get("job_id"), record.get("id")
    if not job_id or not execution_id:
        return False
    try:
        from cron.jobs import get_job
        from cron.scheduler_authority import _lift_pause
        job = get_job(str(job_id))
        if job is None or job.get("state") != "paused":
            return False
        paused_by = job.get("paused_by_execution")
        if paused_by is not None:
            own = str(paused_by) == str(execution_id)
        else:
            own = (not job.get("paused_reason")
                   and _inside_window(job.get("paused_at"),
                                      record.get("started_at") or record.get("claimed_at"),
                                      record.get("finished_at")))
        if not own:
            return False
        pause = {"paused_at": job.get("paused_at"), "reason": job.get("paused_reason")}
        _lift_pause(str(job_id), pause)
        lifted = (get_job(str(job_id)) or {}).get("state") != "paused"
        if lifted:
            logger.info("Job '%s': own-pause by execution %s lifted at its terminal state",
                        job_id, execution_id)
        return lifted
    except Exception:
        logger.warning("own-pause lift failed for job %s execution %s", job_id, execution_id,
                       exc_info=True)
        return False
