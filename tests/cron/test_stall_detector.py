"""Scheduler stall detector (S1-12 change C): stalled jobs are noticed by the scheduler itself.

Recoverable is only a scheduler-written marker: ``paused_by_execution`` whose execution is
already over (the terminal own-pause lift never ran). An operator pause is recorded on the job
and notified once per episode — never lifted. Overdue scheduled jobs are notified, never fired.

S1-13 heartbeat: a job's ``heartbeat_path`` pulse file older than ``heartbeat_max_age_s`` flags
kind 'heartbeat' once per episode, even while an execution is live; a fresh or missing file
clears it.
"""
import os
from datetime import timedelta

import pytest

from cron import executions, jobs
from cron.stall_detector import sweep


def _job(**kw):
    return jobs.create_job(prompt='work', schedule='every 1h', deliver='local', **kw)


def _finished_fire(job):
    fire = executions.create_execution(job['id'], source='test')['id']
    assert executions.mark_execution_running(fire)
    assert executions.finish_execution(fire, success=True)
    return fire


def _notices():
    seen = []

    def notify(job, kind, text):
        seen.append((job['id'], kind, text))

    return seen, notify


def _exec_db(tmp_path, monkeypatch):
    monkeypatch.setattr(executions, 'EXECUTIONS_FILE', tmp_path / 'cron' / 'executions.db')


def test_own_pause_leftover_after_a_terminal_row_is_lifted(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _finished_fire(job)
        jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
        assert jobs.get_job(job['id'])['state'] == 'paused'
        seen, notify = _notices()
        actions = sweep(now=jobs._hermes_now() + timedelta(minutes=2), notify=notify)
        saved = jobs.get_job(job['id'])
        assert (saved['state'], saved['enabled']) == ('scheduled', True)
        assert saved.get('paused_by_execution') is None
        assert not seen
        assert any(a['action'] == 'lifted' and a['job_id'] == job['id'] for a in actions), actions


def test_own_pause_with_a_running_row_is_left_to_the_dead_owner_sweep(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
        # A foreign owner whose process is gone: not live, yet the row is still claimed/running.
        with executions._transaction() as conn:
            conn.execute("UPDATE executions SET process_id='foreign', pid=999999 WHERE id=?", (fire,))
        actions = sweep(now=jobs._hermes_now() + timedelta(minutes=2), notify=lambda *a: None)
        assert jobs.get_job(job['id'])['state'] == 'paused'
        assert not any(a['action'] == 'lifted' for a in actions)
        # The dead-owner sweep terminalizes the row unknown -> own-pause lift resumes the job.
        assert executions.recover_interrupted_executions() >= 1
        saved = jobs.get_job(job['id'])
        assert (saved['state'], saved['enabled']) == ('scheduled', True)


def test_operator_pause_is_notified_once_and_never_lifted(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        jobs.pause_job(job['id'], reason='operator hold')
        seen, notify = _notices()
        t1 = jobs._hermes_now() + timedelta(minutes=31)
        sweep(now=t1, notify=notify)
        saved = jobs.get_job(job['id'])
        assert (saved['state'], saved['enabled']) == ('paused', False)
        assert saved['stall_kind'] == 'paused' and saved['stall_detected_at']
        assert saved['stall_notified_at']
        assert len(seen) == 1 and seen[0][1] == 'paused' and 'not resumed' in seen[0][2]
        sweep(now=t1 + timedelta(minutes=5), notify=notify)
        assert len(seen) == 1  # once per episode
        assert jobs.get_job(job['id'])['state'] == 'paused'


def test_operator_pause_younger_than_the_threshold_is_untouched(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        jobs.pause_job(job['id'], reason='operator hold')
        seen, notify = _notices()
        actions = sweep(now=jobs._hermes_now() + timedelta(minutes=10), notify=notify)
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'paused' and not seen
        assert not saved.get('stall_detected_at') and not actions


def test_paused_job_with_a_live_execution_is_not_a_stall(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        jobs.pause_job(job['id'], reason='operator hold')
        seen, notify = _notices()
        actions = sweep(now=jobs._hermes_now() + timedelta(hours=2), notify=notify)
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'paused' and not seen and not actions
        assert not saved.get('stall_detected_at')


def test_overdue_scheduled_job_is_flagged_and_notified_once(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        stored = jobs.load_jobs()
        rec = next(j for j in stored if j['id'] == job['id'])
        rec['next_run_at'] = (jobs._hermes_now() - timedelta(minutes=20)).isoformat()
        jobs.save_jobs(stored)
        seen, notify = _notices()
        sweep(now=jobs._hermes_now(), notify=notify)
        saved = jobs.get_job(job['id'])
        assert saved['stall_kind'] == 'overdue' and saved['stall_detected_at']
        assert len(seen) == 1 and seen[0][1] == 'overdue' and 'past its next run' in seen[0][2]
        assert saved['next_run_at'] == rec['next_run_at']  # never fired or moved by the detector
        sweep(now=jobs._hermes_now(), notify=notify)
        assert len(seen) == 1


def test_a_merely_due_job_is_not_overdue(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        stored = jobs.load_jobs()
        rec = next(j for j in stored if j['id'] == job['id'])
        rec['next_run_at'] = (jobs._hermes_now() - timedelta(minutes=5)).isoformat()
        jobs.save_jobs(stored)
        seen, notify = _notices()
        actions = sweep(now=jobs._hermes_now(), notify=notify)
        assert not seen and not actions
        assert not jobs.get_job(job['id']).get('stall_detected_at')


def test_stall_fields_clear_when_the_job_resumes_and_a_later_episode_notifies_again(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        stored = jobs.load_jobs()
        rec = next(j for j in stored if j['id'] == job['id'])
        rec['next_run_at'] = (jobs._hermes_now() - timedelta(minutes=20)).isoformat()
        jobs.save_jobs(stored)
        seen, notify = _notices()
        sweep(now=jobs._hermes_now(), notify=notify)
        assert len(seen) == 1
        # next run advances (a tick dispatched it): no longer stalled -> cleared
        jobs.update_job(job['id'], {'next_run_at': (jobs._hermes_now() + timedelta(hours=1)).isoformat()})
        sweep(now=jobs._hermes_now(), notify=notify)
        saved = jobs.get_job(job['id'])
        assert not saved.get('stall_detected_at') and not saved.get('stall_kind')
        # a new overdue episode notifies again
        jobs.update_job(job['id'], {'next_run_at': (jobs._hermes_now() - timedelta(minutes=20)).isoformat()})
        sweep(now=jobs._hermes_now(), notify=notify)
        assert len(seen) == 2


def test_loop_job_leftover_own_pause_resumes_at_loop_delay_in_its_session(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(loop=True, loop_delay_s=30)
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        fire = _finished_fire(job)
        jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
        sweep(now=jobs._hermes_now() + timedelta(minutes=2), notify=lambda *a: None)
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'scheduled' and saved['loop_session_id'] == 'loop-sess'
        delay = (jobs._parse_aware(saved['next_run_at']) - jobs._hermes_now()).total_seconds()
        assert 15 <= delay <= 45, saved['next_run_at']


def test_a_newer_operator_pause_without_the_marker_is_never_lifted(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _finished_fire(job)
        jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
        jobs.pause_job(job['id'], reason='operator hold')
        assert jobs.get_job(job['id']).get('paused_by_execution') is None
        sweep(now=jobs._hermes_now() + timedelta(minutes=2), notify=lambda *a: None)
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'paused' and saved['paused_reason'] == 'operator hold'


def test_tick_hook_calls_the_sweep(monkeypatch):
    from cron import scheduler_tick
    import cron.stall_detector as stall_detector

    calls = []
    monkeypatch.setattr(stall_detector, 'sweep', lambda *a, **k: calls.append(1) or [])

    class _Sched:
        class logger:
            @staticmethod
            def info(*a, **k):
                pass

            @staticmethod
            def warning(*a, **k):
                pass

    scheduler_tick._stall_sweep(_Sched())
    assert calls == [1]


def test_sweep_swallows_a_failing_notify_and_flags_the_job(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        jobs.pause_job(job['id'], reason='operator hold')

        def boom(*a):
            raise RuntimeError('no delivery route')

        sweep(now=jobs._hermes_now() + timedelta(minutes=31), notify=boom)
        saved = jobs.get_job(job['id'])
        assert saved['stall_kind'] == 'paused' and saved['stall_detected_at']
        assert not saved.get('stall_notified_at')  # not delivered -> retried on the next sweep
        assert saved['state'] == 'paused'


# --- S1-13 long-job heartbeat ---------------------------------------------------------------

def _heartbeat_store(tmp_path, monkeypatch, *, age_s=None, max_age_s=60):
    """A cron store with one job carrying a heartbeat file written *age_s* before now."""
    _exec_db(tmp_path, monkeypatch)
    hb = tmp_path / 'pulse'
    now = jobs._hermes_now()
    if age_s is not None:
        hb.write_text('x')
        at = now.timestamp() - age_s
        os.utime(hb, (at, at))
    return hb, now, max_age_s


def test_fresh_heartbeat_file_is_not_flagged(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch, age_s=5)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        assert job['heartbeat_path'] == str(hb) and job['heartbeat_max_age_s'] == max_age
        seen, notify = _notices()
        actions = sweep(now=now, notify=notify)
        saved = jobs.get_job(job['id'])
        assert not seen and not actions
        assert not saved.get('stall_detected_at') and not saved.get('stall_kind')


def test_stale_heartbeat_is_flagged_with_the_mtime_and_notified_once(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch, age_s=120)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        seen, notify = _notices()
        sweep(now=now, notify=notify)
        saved = jobs.get_job(job['id'])
        assert saved['stall_kind'] == 'heartbeat' and saved['stall_detected_at']
        assert saved['stall_notified_at']
        detected = jobs._parse_aware(saved['stall_detected_at']).timestamp()
        assert abs(detected - os.path.getmtime(hb)) < 1  # the evidence is the file's mtime
        assert len(seen) == 1 and seen[0][1] == 'heartbeat'
        assert 'stale' in seen[0][2] and str(hb) in seen[0][2]
        sweep(now=now + timedelta(minutes=5), notify=notify)
        assert len(seen) == 1  # once per episode
        assert jobs.get_job(job['id'])['stall_kind'] == 'heartbeat'


def test_touched_heartbeat_clears_and_a_later_stale_episode_notifies_again(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch, age_s=120)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        seen, notify = _notices()
        sweep(now=now, notify=notify)
        assert len(seen) == 1
        os.utime(hb, (now.timestamp(), now.timestamp()))  # the long work pulses: fresh
        actions = sweep(now=now + timedelta(seconds=30), notify=notify)
        saved = jobs.get_job(job['id'])
        assert not saved.get('stall_detected_at') and not saved.get('stall_kind')
        assert any(a['action'] == 'cleared' for a in actions), actions
        later = now + timedelta(minutes=10)
        os.utime(hb, (later.timestamp() - 120, later.timestamp() - 120))
        sweep(now=later, notify=notify)
        assert len(seen) == 2 and seen[1][1] == 'heartbeat'


def test_missing_heartbeat_file_is_not_flagged(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch)  # no file written
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        seen, notify = _notices()
        actions = sweep(now=now, notify=notify)
        saved = jobs.get_job(job['id'])
        assert not seen and not actions and not saved.get('stall_detected_at')


def test_stale_heartbeat_on_a_paused_job_follows_the_paused_rules(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch, age_s=600)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        jobs.pause_job(job['id'], reason='operator hold')
        seen, notify = _notices()
        sweep(now=now + timedelta(minutes=1), notify=notify)  # young pause: no notice
        assert not seen
        assert jobs.get_job(job['id']).get('stall_kind') != 'heartbeat'
        sweep(now=now + timedelta(minutes=31), notify=notify)
        saved = jobs.get_job(job['id'])
        assert saved['stall_kind'] == 'paused' and len(seen) == 1 and seen[0][1] == 'paused'


def test_live_execution_does_not_suppress_a_stale_heartbeat(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch, age_s=120)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        seen, notify = _notices()
        sweep(now=now, notify=notify)
        saved = jobs.get_job(job['id'])
        assert saved['stall_kind'] == 'heartbeat' and len(seen) == 1


def test_overdue_wins_over_a_stale_heartbeat(tmp_path, monkeypatch):
    hb, now, max_age = _heartbeat_store(tmp_path, monkeypatch, age_s=120)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job(heartbeat_path=str(hb), heartbeat_max_age_s=max_age)
        stored = jobs.load_jobs()
        rec = next(j for j in stored if j['id'] == job['id'])
        rec['next_run_at'] = (now - timedelta(minutes=20)).isoformat()
        jobs.save_jobs(stored)
        seen, notify = _notices()
        sweep(now=now, notify=notify)
        assert jobs.get_job(job['id'])['stall_kind'] == 'overdue'
        assert len(seen) == 1 and seen[0][1] == 'overdue'


def test_heartbeat_field_validation(tmp_path, monkeypatch):
    _exec_db(tmp_path, monkeypatch)
    with jobs.use_cron_store(tmp_path / 'cron'):
        base = dict(prompt='work', schedule='every 1h', deliver='local')
        with pytest.raises(ValueError):
            jobs.create_job(**base, heartbeat_path='pulse.txt', heartbeat_max_age_s=60)
        with pytest.raises(ValueError):
            jobs.create_job(**base, heartbeat_path=str(tmp_path / 'p'), heartbeat_max_age_s=29)
        with pytest.raises(ValueError):
            jobs.create_job(**base, heartbeat_path=str(tmp_path / 'p'))
        with pytest.raises(ValueError):
            jobs.create_job(**base, heartbeat_max_age_s=60)
        job = _job()
        with pytest.raises(ValueError):
            jobs.update_job(job['id'], {'heartbeat_path': str(tmp_path / 'p')})
        with pytest.raises(ValueError):
            jobs.update_job(job['id'], {'heartbeat_max_age_s': 60})
        jobs.update_job(job['id'], {'heartbeat_path': str(tmp_path / 'p'), 'heartbeat_max_age_s': 60})
        assert jobs.get_job(job['id'])['heartbeat_max_age_s'] == 60
        with pytest.raises(ValueError):
            jobs.update_job(job['id'], {'heartbeat_path': None})  # half-clear refused
        jobs.update_job(job['id'], {'heartbeat_path': None, 'heartbeat_max_age_s': None})
        saved = jobs.get_job(job['id'])
        assert not saved.get('heartbeat_path') and not saved.get('heartbeat_max_age_s')
