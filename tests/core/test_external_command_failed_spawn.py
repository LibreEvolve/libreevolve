from types import SimpleNamespace
import os
import threading
import pytest
import libreevolve.core.external_command_policy as policy

@pytest.mark.skipif(os.name != 'posix', reason='POSIX ownership')
@pytest.mark.parametrize('api', ['posix_spawn', 'posix_spawnp'])
@pytest.mark.parametrize('failure', ['watcher', 'registration'])
def test_failed_posix_spawn_launch_reaps_unreturned_pid(monkeypatch, api, failure):
    runtime = policy.ExternalCommandPolicyRuntime({}, None)
    pid = 123456789
    runtime._originals[(os, api)] = lambda *a, **k: pid
    monkeypatch.setattr(runtime, '_kill_tree', lambda p: {'attempted': True})
    flags_seen = []
    def observe(which, selected, flags):
        flags_seen.append(flags)
        return SimpleNamespace(si_pid=pid, si_status=9)
    monkeypatch.setattr(os, 'waitid', raising=False, value=observe)
    reaped = []
    monkeypatch.setattr(os, 'waitpid', lambda p, flags: reaped.append(p) or (p, 9))
    def fail_start(*a, **k):
        raise RuntimeError('synthetic watcher start failure')
    if failure == 'watcher':
        monkeypatch.setattr(threading.Thread, 'start', fail_start)
    else:
        monkeypatch.setattr(runtime, '_assign_process_job', fail_start)
    with pytest.raises(RuntimeError, match='synthetic watcher'):
        runtime._os_launch(api, ('tool', ['tool'], {}), {})
    assert runtime.telemetry()['accounting']['active_children'] == 0
    assert reaped == [pid] or (
        hasattr(os, 'WNOWAIT') and any(not flags & os.WNOWAIT for flags in flags_seen)
    ), (
        'PID never returned; failure cleanup discarded ownership without consuming exit status', flags_seen, reaped)

@pytest.mark.skipif(os.name != 'posix', reason='POSIX ownership')
def test_successful_posix_spawn_keeps_caller_wait_ownership(monkeypatch):
    runtime = policy.ExternalCommandPolicyRuntime({}, None)
    pid = 123456789
    runtime._originals[(os, 'posix_spawn')] = lambda *a, **k: pid
    monkeypatch.setattr(runtime, '_start_process_watcher', lambda *a: None)
    monkeypatch.setattr(os, 'waitid', raising=False, value=lambda *a: SimpleNamespace(si_pid=pid, si_status=0))
    reaped = []
    monkeypatch.setattr(os, 'waitpid', lambda p, flags: reaped.append(p) or (p, 0))
    assert runtime._os_launch('posix_spawn', ('tool', ['tool'], {}), {}) == pid
    assert runtime.telemetry()['accounting']['active_children'] == 0
    assert reaped == []

@pytest.mark.skipif(os.name != 'posix', reason='POSIX ownership')
def test_failed_spawn_already_reaped_is_harmless(monkeypatch):
    tracked = policy._TrackedPid(123456789)
    def already_reaped(*a):
        raise ChildProcessError('fixture already reaped')
    monkeypatch.setattr(os, 'waitpid', already_reaped)
    tracked._reap_failed_launch()

@pytest.mark.skipif(os.name != 'posix', reason='POSIX ownership')
def test_failed_spawn_reap_error_is_reported(monkeypatch):
    runtime = policy.ExternalCommandPolicyRuntime({}, None)
    pid = 123456789
    runtime._originals[(os, 'posix_spawn')] = lambda *a, **k: pid
    monkeypatch.setattr(runtime, '_kill_tree', lambda p: {'attempted': True})
    monkeypatch.setattr(os, 'waitid', raising=False, value=lambda *a: SimpleNamespace(si_pid=pid, si_status=9))
    def failed_wait(*a):
        raise OSError('synthetic reap failure')
    def failed_start(*a):
        raise RuntimeError('synthetic watcher failure')
    monkeypatch.setattr(os, 'waitpid', failed_wait)
    monkeypatch.setattr(threading.Thread, 'start', failed_start)
    with pytest.raises(RuntimeError, match='synthetic watcher'):
        runtime._os_launch('posix_spawn', ('tool', ['tool'], {}), {})
    event = runtime.telemetry()['events'][0]
    assert event['launch_cleanup_incomplete'] is True
    assert event['launch_reap_error'] == 'synthetic reap failure'
