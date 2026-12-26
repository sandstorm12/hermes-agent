"""Own-pause lease: a cron run that pauses its own job never leaves it paused after the run ends.

The pause records the execution that asked (paused_by_execution); the terminal state of that
execution (completed / failed / cancelled / unknown) lifts exactly that pause. Operator pauses
are never lifted.
"""
import json

from cron import executions, jobs
from cron.own_pause import lift_own_pause, own_pause_execution_id
from tools import cronjob_tools


def _job():
    return jobs.create_job(prompt='report', schedule='every 1h', deliver='local')


def _fire(job, *, started=True):
    fire = executions.create_execution(job['id'], source='test')['id']
    if started:
        assert executions.mark_execution_running(fire)
    return fire


def test_own_pause_is_lifted_when_the_run_completes(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _fire(job)
        jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
        paused = jobs.get_job(job['id'])
        assert paused['state'] == 'paused' and paused['paused_by_execution'] == fire
        executions.finish_execution(fire, success=True)
        saved = jobs.get_job(job['id'])
        assert (saved['state'], saved['enabled']) == ('scheduled', True)
        assert saved.get('paused_by_execution') is None
        assert saved['paused_at'] is None and saved['paused_reason'] is None


def test_own_pause_is_lifted_on_failed_cancelled_and_unknown_endings(tmp_path):
    for ending in ('failed', 'cancelled', 'unknown'):
        with jobs.use_cron_store(tmp_path / ending):
            job = _job()
            fire = _fire(job)
            jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
            if ending == 'failed':
                executions.finish_execution(fire, success=False, error='boom')
            elif ending == 'cancelled':
                executions.finish_execution(fire, success=False, cancelled=True)
            else:
                assert executions.give_up_execution(fire, reason='cron admission unverified')
            saved = jobs.get_job(job['id'])
            assert (saved['state'], saved['enabled']) == ('scheduled', True), ending
            assert saved.get('paused_by_execution') is None, ending


def test_operator_pause_before_the_run_is_never_lifted(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        jobs.pause_job(job['id'], reason='operator hold')
        fire = _fire(job)
        executions.finish_execution(fire, success=True)
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'paused' and saved['paused_reason'] == 'operator hold'
        assert saved['enabled'] is False


def test_pause_after_the_terminal_state_is_not_lifted(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _fire(job)
        executions.finish_execution(fire, success=True)
        record = executions.get_execution(fire)
        jobs.pause_job(job['id'])  # operator pause, no reason: only the run window could claim it
        # this pause instant is after the run finished — outside the run window
        assert lift_own_pause(dict(record, finished_at='2000-01-01T00:00:00+00:00')) is False
        assert jobs.get_job(job['id'])['state'] == 'paused'


def test_resume_clears_the_own_pause_marker(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _fire(job)
        jobs.pause_job(job['id'], by_execution=fire)
        assert jobs.get_job(job['id'])['paused_by_execution'] == fire
        jobs.resume_job(job['id'])
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'scheduled'
        assert saved.get('paused_by_execution') is None


def test_a_newer_operator_pause_survives_the_runs_terminal_state(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _fire(job)
        jobs.pause_job(job['id'], reason='suite run', by_execution=fire)
        jobs.resume_job(job['id'])
        jobs.pause_job(job['id'], reason='operator hold')  # newer pause, no execution marker
        assert jobs.get_job(job['id'])['paused_by_execution'] is None
        executions.finish_execution(fire, success=True)
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'paused' and saved['paused_reason'] == 'operator hold'


def test_cron_pause_from_the_runs_subprocess_records_the_execution(tmp_path, monkeypatch):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _fire(job)
        monkeypatch.setenv('HERMES_CRON_JOB_ID', job['id'])
        monkeypatch.setenv('HERMES_CRON_EXECUTION_ID', fire)
        assert own_pause_execution_id(job['id']) == fire
        out = json.loads(cronjob_tools.cronjob(action='pause', job_id=job['id'], reason='suite run'))
        assert out.get('success') is True, out
        assert jobs.get_job(job['id'])['paused_by_execution'] == fire
        # the same env pausing ANOTHER job is not that job's own pause
        other = _job()
        json.loads(cronjob_tools.cronjob(action='pause', job_id=other['id']))
        assert jobs.get_job(other['id'])['paused_by_execution'] is None


def test_a_users_own_cli_pause_has_no_execution_marker(tmp_path, monkeypatch):
    monkeypatch.delenv('HERMES_CRON_JOB_ID', raising=False)
    monkeypatch.delenv('HERMES_CRON_EXECUTION_ID', raising=False)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        assert own_pause_execution_id(job['id']) is None
        out = json.loads(cronjob_tools.cronjob(action='pause', job_id=job['id'], reason='hold'))
        assert out.get('success') is True, out
        assert jobs.get_job(job['id'])['paused_by_execution'] is None
        assert jobs.get_job(job['id'])['state'] == 'paused'


def test_incident_replay_pause_from_the_run_then_cap_is_resumed(tmp_path, monkeypatch):
    """Incident replay without the keeper: the run pauses its own job through the CLI env, then
    ends (the scheduler books the terminal execution) — the job is scheduled again."""
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = _job()
        fire = _fire(job)
        monkeypatch.setenv('HERMES_CRON_JOB_ID', job['id'])
        monkeypatch.setenv('HERMES_CRON_EXECUTION_ID', fire)
        json.loads(cronjob_tools.cronjob(action='pause', job_id=job['id'], reason='suite in flight'))
        assert jobs.get_job(job['id'])['state'] == 'paused'
        executions.finish_execution(fire, success=False, error='iteration cap')
        saved = jobs.get_job(job['id'])
        assert (saved['state'], saved['enabled']) == ('scheduled', True)
        assert saved.get('paused_by_execution') is None


def test_cron_run_identity_is_bridged_into_the_tool_subprocess_env(monkeypatch):
    from gateway.session_context import _VAR_MAP
    from terminal_backends.local import _inject_session_context_env
    tokens = [_VAR_MAP['HERMES_CRON_JOB_ID'].set('job-1'),
              _VAR_MAP['HERMES_CRON_EXECUTION_ID'].set('exec-9')]
    try:
        env = {}
        _inject_session_context_env(env)
        assert env.get('HERMES_CRON_JOB_ID') == 'job-1'
        assert env.get('HERMES_CRON_EXECUTION_ID') == 'exec-9'
    finally:
        for token in reversed(tokens):
            token.var.reset(token)
    env = {}
    _inject_session_context_env(env)
    assert 'HERMES_CRON_JOB_ID' not in env and 'HERMES_CRON_EXECUTION_ID' not in env


def test_the_run_scope_binds_the_identity_and_resets_it(tmp_path):
    from cron.scheduler import _CronRunScope
    from gateway.session_context import get_session_env
    scope = _CronRunScope({'workdir': str(tmp_path)}, 'job-7', 'exec-3')
    try:
        scope.enter()
        assert get_session_env('HERMES_CRON_JOB_ID') == 'job-7'
        assert get_session_env('HERMES_CRON_EXECUTION_ID') == 'exec-3'
    finally:
        scope.exit()
    assert (get_session_env('HERMES_CRON_JOB_ID') or '') == ''
    assert (get_session_env('HERMES_CRON_EXECUTION_ID') or '') == ''
