"""Loop-mode cron jobs (S1-12): a loop job re-runs after loop_delay_s in ONE session.

L1: loop/loop_delay_s/loop_max_iterations fields — after a terminal run the next run is at
now+loop_delay_s (not the cron slot); [DONE] in the response or the iteration cap ends the chain
(back to the cron schedule); a paused job is not rescheduled and resuming re-arms the loop.
L2: the chain's session id is stored as loop_session_id; the next iteration's submit reuses that
session (same sid, refreshed policy for the new request so refuses_input accepts its row).
"""
import asyncio
from types import SimpleNamespace

import pytest

from cron import jobs
from cron.loop_mode import DEFAULT_LOOP_DELAY_S, has_done_marker


def _delay(job):
    return (jobs._parse_aware(job['next_run_at']) - jobs._hermes_now()).total_seconds()


def test_loop_job_reschedules_at_loop_delay_not_the_cron_slot(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        assert job['loop'] is True and job['loop_delay_s'] == 30
        assert jobs.mark_job_run(job['id'], success=True) is True
        saved = jobs.get_job(job['id'])
        assert saved['loop'] is True and saved['loop_iterations'] == 1
        assert 15 <= _delay(saved) <= 40, saved['next_run_at']
        # a job without loop keeps the next cron slot
        plain = jobs.create_job(prompt='plain', schedule='every 1h', deliver='local')
        jobs.mark_job_run(plain['id'], success=True)
        assert _delay(jobs.get_job(plain['id'])) > 60


def test_loop_delay_defaults_to_60_and_is_validated(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, deliver='local')
        assert job['loop_delay_s'] == DEFAULT_LOOP_DELAY_S
        with pytest.raises(ValueError):
            jobs.create_job(prompt='x', schedule='every 1h', loop_delay_s=30, deliver='local')
        with pytest.raises(ValueError):
            jobs.create_job(prompt='x', schedule='every 1h', loop=True, loop_delay_s=1, deliver='local')
        with pytest.raises(ValueError):
            jobs.create_job(prompt='x', schedule='every 1h', loop=True, loop_max_iterations=0, deliver='local')
        with pytest.raises(ValueError):
            jobs.create_job(prompt='x', schedule='in 30m', loop=True, deliver='local')
        # update path: the delay needs loop; turning loop off clears the chain fields
        plain = jobs.create_job(prompt='p', schedule='every 1h', deliver='local')
        with pytest.raises(ValueError):
            jobs.update_job(plain['id'], {'loop_delay_s': 10})
        on = jobs.update_job(plain['id'], {'loop': True, 'loop_delay_s': 15})
        assert on['loop'] is True and on['loop_delay_s'] == 15
        off = jobs.update_job(plain['id'], {'loop': False})
        assert not off.get('loop')
        assert 'loop_delay_s' not in off and 'loop_session_id' not in off


def test_done_marker_detection():
    assert has_done_marker('Finished the report.\n[DONE]') is True
    assert has_done_marker('[DONE]') is True
    assert has_done_marker('work done [DONE]') is True
    assert has_done_marker('still not [DONE] yet, continuing') is False
    assert has_done_marker('') is False
    assert has_done_marker(None) is False


def test_done_marker_ends_the_loop_and_returns_to_the_cron_schedule(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        continued = jobs.get_job(job['id'])
        assert continued['loop_session_id'] == 'loop-sess' and continued['loop'] is True
        jobs.mark_job_run(job['id'], success=True, loop_done=True)
        saved = jobs.get_job(job['id'])
        assert not saved.get('loop')
        assert saved.get('loop_session_id') is None and saved.get('loop_iterations') is None
        assert _delay(saved) > 60  # back on the 1h cron slot


def test_loop_max_iterations_ends_the_chain(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, loop_delay_s=30,
                              loop_max_iterations=2, deliver='local')
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        first = jobs.get_job(job['id'])
        assert first['loop'] is True and first['loop_iterations'] == 1
        assert _delay(first) <= 40
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        second = jobs.get_job(job['id'])
        assert not second.get('loop')
        assert second.get('loop_iterations') is None
        assert _delay(second) > 60  # the third iteration is not scheduled


def test_paused_loop_job_is_not_rescheduled_and_resume_rearms_the_loop(tmp_path):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        jobs.pause_job(job['id'], reason='hold')
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        paused = jobs.get_job(job['id'])
        assert paused['state'] == 'paused'
        assert _delay(paused) > 60  # not moved to now+delay while paused
        jobs.resume_job(job['id'])
        resumed = jobs.get_job(job['id'])
        assert resumed['loop_session_id'] == 'loop-sess'
        assert 15 <= _delay(resumed) <= 40  # resume continues the chain after the loop delay


def _authority(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from persistence_assembly import open_persistence, profile_scope

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    persistence = open_persistence(profile_scope(home=tmp_path))
    store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path / 'sessions')
    store._db, store._persistence_beside = persistence, lambda pinned: pinned
    runner = SimpleNamespace(_draining=False, session_store=store, adapters={},
                             _cached_agent_for=lambda route: None,
                             _evict_cached_agent=lambda route: None)
    authority = SessionAuthority(runner, profile_id='default', instance_id='first',
                                 epoch=persistence.runtime.begin_epoch(instance_id='first'),
                                 persistence=persistence)
    runner.session_authority = authority
    from gateway.config import Platform
    from gateway.session_local_recovery import local_adapter_map
    runner._adapter_for_source = lambda source: local_adapter_map(authority).get(Platform.LOCAL)
    return authority, persistence


def test_loop_iteration_reuses_the_job_session_and_refreshes_its_policy(tmp_path, monkeypatch):
    from gateway import session_cron
    from gateway.session_local import commit_local_session
    from gateway.session_local_recovery import restore_local_session
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

    (tmp_path / 'home').mkdir()
    from cron import scheduler as cron_scheduler
    monkeypatch.setattr(cron_scheduler, '_load_cron_job_config',
                        lambda job, jid, name: SimpleNamespace(model='fixture-model'))

    async def probe():
        with jobs.use_cron_store(tmp_path / 'cron'):
            job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, loop_delay_s=30,
                                  deliver='local', model='fixture-model')
            plain = jobs.create_job(prompt='plain', schedule='every 1h', deliver='local',
                                    model='fixture-model')
            authority, persistence = _authority(tmp_path / 'home', monkeypatch)
            try:
                actor = session_cron._actor(authority, None)

                # iteration 1: a fresh session for the first request
                first, req1 = session_cron._create(
                    authority, actor, {'job_id': job['id'], 'request_id': 'fire-1', 'extra_prompt': None})
                assert isinstance(first, dict) and 'session_id' in first
                commit_local_session(persistence, epoch=authority.epoch, receipt=first)
                sid1 = first['session_id']
                assert restore_local_session(authority, sid1).session_id == sid1

                # iteration 1 ends: the scheduler books it with the fire's session id
                jobs.mark_job_run(job['id'], success=True, run_session_id=sid1)
                stored = jobs.get_job(job['id'])
                assert stored['loop_session_id'] == sid1 and stored['loop'] is True

                # iteration 2: a new request on the same job -> the SAME session, refreshed policy
                plan, req2 = session_cron._create(
                    authority, actor, {'job_id': job['id'], 'request_id': 'fire-2', 'extra_prompt': None})
                assert isinstance(plan, dict) and plan.get('loop_session_id') == sid1, plan
                session_cron._commit_loop_policy(authority, plan)
                ref2 = restore_local_session(authority, plan['loop_session_id'])
                assert ref2.session_id == sid1

                from gateway.config import Platform
                from gateway.session_local_recovery import local_adapter_map
                policy = local_adapter_map(authority)[Platform.LOCAL].policies[sid1]
                import json
                data = json.loads(policy.request_json)
                assert data['request_id'] == req2 and data['request_id'] != req1
                row2 = {'payload': {'text': ''}, 'request_id': req2, 'principal_id': CRON_PRINCIPAL_ID}
                row1 = {'payload': {'text': ''}, 'request_id': req1, 'principal_id': CRON_PRINCIPAL_ID}
                assert session_cron.refuses_input(authority, ref2, row2) is False
                assert session_cron.refuses_input(authority, ref2, row1) is True

                # a non-loop job still gets a fresh session per fire
                a, reqa = session_cron._create(
                    authority, actor, {'job_id': plain['id'], 'request_id': 'pfire-1', 'extra_prompt': None})
                b, reqb = session_cron._create(
                    authority, actor, {'job_id': plain['id'], 'request_id': 'pfire-2', 'extra_prompt': None})
                assert a['session_id'] != b['session_id']

                # a stale loop_session_id (session gone) falls back to a fresh session
                jobs.update_job(job['id'], {'loop_session_id': 'no-such-session'})
                fresh, _ = session_cron._create(
                    authority, actor, {'job_id': job['id'], 'request_id': 'fire-3', 'extra_prompt': None})
                assert 'session_id' in fresh and fresh['session_id'] != sid1
            finally:
                persistence.close()

    asyncio.run(probe())


def _dispatch_stamp(job_id, *, hours=1, pending=True):
    """A tick dispatched an iteration: next_run_at advanced, pending_slot stamped (cron/jobs.py
    _evaluate_due_job ~line 3326)."""
    from datetime import timedelta

    stored = jobs.load_jobs()
    rec = next(j for j in stored if j['id'] == job_id)
    now = jobs._hermes_now()
    rec['next_run_at'] = (now + timedelta(hours=hours)).isoformat()
    if pending:
        rec['pending_slot'] = {'scheduled_at': (now - timedelta(minutes=1)).isoformat(),
                               'at': now.isoformat(), 'by': 'test'}
    jobs.save_jobs(stored)


def test_unknown_loop_execution_rearms_the_chain_in_the_same_session(tmp_path):
    from cron import executions
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='work', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        _dispatch_stamp(job['id'])
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        assert executions.give_up_execution(fire, reason='owner gone')
        saved = jobs.get_job(job['id'])
        assert 15 <= _delay(saved) <= 40, saved['next_run_at']
        assert saved.get('pending_slot') is None
        assert saved['loop_session_id'] == 'loop-sess' and saved['loop_iterations'] == 1
        assert saved['loop'] is True


def test_unknown_execution_of_a_non_loop_job_is_untouched(tmp_path):
    from cron import executions
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='p', schedule='every 1h', deliver='local')
        _dispatch_stamp(job['id'])
        before = jobs.get_job(job['id'])['next_run_at']
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        assert executions.give_up_execution(fire, reason='owner gone')
        saved = jobs.get_job(job['id'])
        assert saved['next_run_at'] == before and saved.get('pending_slot')


def test_operator_paused_loop_job_is_not_rearmed_by_recovery(tmp_path):
    from cron import executions
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='w', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        jobs.pause_job(job['id'], reason='operator hold')
        before = jobs.get_job(job['id'])['next_run_at']
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        assert executions.give_up_execution(fire, reason='owner gone')
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'paused' and saved['next_run_at'] == before


def test_self_paused_loop_run_that_ends_unknown_resumes_the_loop(tmp_path):
    from cron import executions
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='w', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        jobs.pause_job(job['id'], reason='suite in flight', by_execution=fire)
        assert jobs.get_job(job['id'])['state'] == 'paused'
        assert executions.give_up_execution(fire, reason='owner gone')
        saved = jobs.get_job(job['id'])
        assert saved['state'] == 'scheduled' and saved['loop'] is True
        assert 15 <= _delay(saved) <= 40


def test_booked_terminal_run_is_not_rescheduled_twice(tmp_path):
    from cron import executions
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='w', schedule='every 1h', loop=True, loop_delay_s=30,
                              deliver='local')
        fire = executions.create_execution(job['id'], source='test')['id']
        assert executions.mark_execution_running(fire)
        jobs.mark_job_run(job['id'], success=True, run_session_id='loop-sess')
        executions.finish_execution(fire, success=True)
        saved = jobs.get_job(job['id'])
        assert saved['loop_session_id'] == 'loop-sess' and 15 <= _delay(saved) <= 40
