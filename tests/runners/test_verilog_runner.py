from pathlib import Path

import pytest

from libreevolve.core.candidate_runner import ProcessOutcome
from libreevolve.runners.verilog import VerilogRunner, VerilogRunnerOptions, VerilogStatus


CANDIDATE = {"mac.v": "module mac; endmodule\n"}
BENCH = {"tb.v": "module tb; endmodule\n"}
PASS = "LIBREEVOLVE_RESULT pass=4 fail=0 cycles=42\n"


def make_runner(tmp_path, outcomes, policy=None, which=None):
    calls = []

    def process(argv, cwd, timeout, env):
        calls.append((argv, cwd, timeout, env))
        assert (cwd / "candidate/mac.v").read_text() == CANDIDATE["mac.v"]
        assert (cwd / "testbench/tb.v").read_text() == BENCH["tb.v"]
        return outcomes.pop(0)

    runner = VerilogRunner(process_runner=process, scratch_parent=tmp_path,
                           which=which or (lambda name, **kw: '/tools/' + name),
                           external_command_policy=policy, host_env={"PATH": "/tools", "PRIVATE_ENV": "hidden"})
    return runner, calls


def test_success_and_cleanup(tmp_path):
    runner, calls = make_runner(tmp_path, [ProcessOutcome(0, '', ''), ProcessOutcome(0, PASS, '')])
    result = runner.run(CANDIDATE, BENCH)
    assert result.status == VerilogStatus.OK
    assert (result.passed, result.failed, result.cycles) == (4, 0, 42)
    assert result.tools == {"compiler": "iverilog", "simulator": "vvp"}
    assert [Path(call[0][0]).name for call in calls] == ['iverilog', 'vvp']
    assert all(call[2] > 0 and 'PRIVATE_ENV' not in call[3] for call in calls)
    assert not calls[0][1].exists()


@pytest.mark.parametrize(('outcomes', 'status', 'count'), [
    ([ProcessOutcome(1, '', 'error')], VerilogStatus.COMPILE_FAILED, 1),
    ([ProcessOutcome(None, '', '', timed_out=True)], VerilogStatus.COMPILE_TIMEOUT, 1),
    ([ProcessOutcome(0, '', ''), ProcessOutcome(None, '', '', timed_out=True)], VerilogStatus.SIMULATION_TIMEOUT, 2),
    ([ProcessOutcome(0, '', ''), ProcessOutcome(1, '', '')], VerilogStatus.SIMULATION_FAILED, 2),
    ([ProcessOutcome(0, '', ''), ProcessOutcome(0, 'LIBREEVOLVE_RESULT pass=3 fail=1 cycles=7\n', '')], VerilogStatus.VECTORS_FAILED, 2),
    ([ProcessOutcome(0, '', ''), ProcessOutcome(0, '', '')], VerilogStatus.MALFORMED_OUTPUT, 2),
    ([ProcessOutcome(None, '', '', spawn_error='missing')], VerilogStatus.SPAWN_ERROR, 1),
])
def test_outcomes(tmp_path, outcomes, status, count):
    runner, calls = make_runner(tmp_path, outcomes)
    assert runner.run(CANDIDATE, BENCH).status == status
    assert len(calls) == count
    assert not calls[0][1].exists()


@pytest.mark.parametrize('output', [
    'LIBREEVOLVE_RESULT pass=1 fail=0 cycles=0',
    'LIBREEVOLVE_RESULT pass=0 fail=0 cycles=1',
    'LIBREEVOLVE_RESULT pass=1 fail=0 cycles=-1',
    'LIBREEVOLVE_RESULT pass=1 fail=0 cycles=1 extra=1',
    PASS + PASS,
    'LIBREEVOLVE_RESULT pass=1 fail=0 cycles=1',  # incomplete line
])
def test_malformed_records(tmp_path, output):
    runner, _ = make_runner(tmp_path, [ProcessOutcome(0, '', ''), ProcessOutcome(0, output, '')])
    assert runner.run(CANDIDATE, BENCH).status == VerilogStatus.MALFORMED_OUTPUT


def test_policy_blocks_each_command(tmp_path):
    runner, calls = make_runner(tmp_path, [], policy={'mode': 'deny'})
    assert runner.run(CANDIDATE, BENCH).status == VerilogStatus.COMMAND_BLOCKED
    assert calls == []
    runner, calls = make_runner(tmp_path, [ProcessOutcome(0, '', '')],
                                policy={'command_allowlist': ['iverilog']})
    assert runner.run(CANDIDATE, BENCH).status == VerilogStatus.COMMAND_BLOCKED
    assert len(calls) == 1


def test_missing_tool(tmp_path):
    runner, calls = make_runner(tmp_path, [], which=lambda name, **kw: None)
    assert runner.run(CANDIDATE, BENCH).status == VerilogStatus.TOOLCHAIN_UNAVAILABLE
    assert calls == []


def test_diagnostics_are_redacted_and_bounded(tmp_path):
    runner, _ = make_runner(tmp_path, [ProcessOutcome(1, '', 'token=secret-value ' + 'x' * 4000)])
    result = runner.run(CANDIDATE, BENCH)
    assert len(result.diagnostic) <= 500
    assert 'secret-value' not in result.diagnostic


@pytest.mark.parametrize('files', [{'../outside.v': 'x'}, {'/absolute.v': 'x'}, {'-bad.v': 'x'}, {}])
def test_invalid_inputs_have_no_side_effects(tmp_path, files):
    runner, calls = make_runner(tmp_path, [])
    with pytest.raises(ValueError):
        runner.run(files, BENCH)
    assert calls == []
    assert list(tmp_path.iterdir()) == []


def test_options_reject_unbounded_timeouts():
    for value in [0, -1, float('inf'), float('nan'), True, 86401]:
        with pytest.raises(ValueError):
            VerilogRunnerOptions(compile_timeout_sec=value)


def test_policy_path_allowlist_and_timeout_cap(tmp_path):
    runner, calls = make_runner(tmp_path, [ProcessOutcome(0, '', ''), ProcessOutcome(0, PASS, '')],
                                policy={'path_allowlist': ['/tools/*'], 'child_timeout_sec': 2})
    assert runner.run(CANDIDATE, BENCH).status == VerilogStatus.OK
    assert [call[2] for call in calls] == [2, 2]
    runner, calls = make_runner(tmp_path, [], policy={'path_allowlist': ['/other/*']})
    assert runner.run(CANDIDATE, BENCH).status == VerilogStatus.COMMAND_BLOCKED
    assert not calls


def test_cleanup_when_process_raises(tmp_path):
    def process(argv, cwd, timeout, env):
        raise RuntimeError('fake process error')

    runner = VerilogRunner(process_runner=process, scratch_parent=tmp_path,
                           which=lambda name, **kwargs: '/tools/' + name)
    with pytest.raises(RuntimeError, match='fake process error'):
        runner.run(CANDIDATE, BENCH)
    assert list(tmp_path.iterdir()) == []


def test_parallel_workspaces_do_not_collide(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)
    roots = []

    def process(argv, cwd, timeout, env):
        if Path(argv[0]).name == 'iverilog':
            roots.append(cwd)
            barrier.wait(timeout=5)
            return ProcessOutcome(0, '', '')
        return ProcessOutcome(0, PASS, '')

    runner = VerilogRunner(process_runner=process, scratch_parent=tmp_path,
                           which=lambda name, **kwargs: '/tools/' + name)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: runner.run(CANDIDATE, BENCH), range(2)))
    assert all(result.status == VerilogStatus.OK for result in results)
    assert len(set(roots)) == 2
    assert not any(root.exists() for root in roots)
