import asyncio
from concurrent.futures import CancelledError, Future
from hashlib import sha256
import math
import os

import numpy as np
import pytest

from libreevolve.core.workload_runner import IncumbentWitness, prepare_workload
from libreevolve.llm.adapter_contract import ProviderAdapterError, ProviderErrorKind


class Clock:
    now = 10.0

    def __call__(self):
        return self.now


def witness(data, score):
    return IncumbentWitness(len(data), sha256(data).hexdigest(), score)


def verify(data):
    return float(data.decode())


@pytest.mark.parametrize('kind', ['inner_search', 'ml_training'])
def test_completed_snapshot_survives_soft_expiry(tmp_path, kind):
    clock = Clock()
    run = prepare_workload(kind, 20, 15, tmp_path, clock=clock)
    assert run.inner_time_budget_sec == 5
    assert run.incumbent_artifact_path.is_relative_to(tmp_path)
    run.incumbent_artifact_path.write_bytes(b'3.5')
    assert run.capture(witness(b'3.5', 3.5), verify).status == 'verified'
    clock.now = 16
    run.incumbent_artifact_path.write_bytes(b'9.0')
    result = run.recover()
    assert (result.status, result.data, result.score) == ('verified', b'3.5', 3.5)


@pytest.mark.parametrize('kind', ['inner_search', 'ml_training'])
def test_toy_workload_recovers_latest_verified_construction_after_timeout(tmp_path, kind):
    clock = Clock()

    def toy_producer(*, inner_time_budget_sec, incumbent_artifact_path):
        deadline = clock() + inner_time_budget_sec
        # The third completion has a valid digest but overstates its score.
        for bits, claimed in [(b'1000', 1), (b'1100', 2), (b'1110', 4), (b'1111', 4)]:
            clock.now += 1
            if clock() >= deadline:
                incumbent_artifact_path.write_bytes(bits[:2])
                raise TimeoutError('interrupted checkpoint')
            incumbent_artifact_path.write_bytes(bits)
            yield witness(bits, claimed)

    def count_ones(data):
        return data.count(b'1')

    statuses = []
    with pytest.raises(TimeoutError, match='interrupted checkpoint'):
        with prepare_workload(kind, 20, 14, tmp_path, clock=clock) as run:
            for completion in toy_producer(
                inner_time_budget_sec=run.inner_time_budget_sec,
                incumbent_artifact_path=run.incumbent_artifact_path,
            ):
                statuses.append(run.capture(completion, count_ones).status)

    assert clock() == run.deadline == 14
    assert statuses == ['verified', 'verified', 'score_mismatch']
    assert run.incumbent_artifact_path.read_bytes() == b'11'
    recovered = run.recover()
    assert (recovered.status, recovered.data, recovered.score) == ('verified', b'1100', 2)
    assert recovered.sha256 == sha256(b'1100').hexdigest()


def test_absent_partial_stale_and_score_mismatch(tmp_path):
    clock = Clock()
    run = prepare_workload('inner_search', 2, 20, tmp_path, clock=clock)
    assert run.recover().status == 'absent'
    path = run.incumbent_artifact_path
    path.write_bytes(b'1')
    assert run.capture(witness(b'123', 123), verify).status == 'partial'
    path.write_bytes(b'456')
    assert run.capture(witness(b'123', 123), verify).status == 'stale'
    path.write_bytes(b'123')
    assert run.capture(witness(b'123', 124), verify).status == 'score_mismatch'
    clock.now = 12
    assert run.recover().status == 'score_mismatch'
    assert run.capture(witness(b'123', 123), verify).status == 'stale'


def test_late_file_is_stale_and_verifier_failure_is_partial(tmp_path):
    clock = Clock()
    run = prepare_workload('ml_training', 1, 20, tmp_path, clock=clock)
    run.incumbent_artifact_path.write_bytes(b'x')
    assert run.capture(witness(b'x', 1), verify).status == 'partial'
    clock.now = 11
    assert run.recover().status == 'partial'
    other = prepare_workload('ml_training', 1, 20, tmp_path, clock=clock)
    other.incumbent_artifact_path.write_bytes(b'1')
    clock.now = 12
    assert other.recover().status == 'stale'


def test_cancelled_verifier_preserves_verified_snapshot(tmp_path):
    future = Future()
    future.cancel()
    original = None

    def await_score(data):
        nonlocal original
        try:
            return future.result()
        except CancelledError as error:
            original = error
            raise

    with prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock()) as run:
        path = run.incumbent_artifact_path
        path.write_bytes(b'1')
        snapshot = run.capture(witness(b'1', 1), verify)
        assert snapshot.status == 'verified'
        path.write_bytes(b'2')
        with pytest.raises(CancelledError) as caught:
            run.capture(witness(b'2', 2), await_score)
        assert caught.value is original
        assert run.recover() == snapshot


@pytest.mark.parametrize('error', [
    ProviderAdapterError(ProviderErrorKind.CANCELLED, 'stopped'),
    ExceptionGroup('verification', [ValueError(), ExceptionGroup('worker', [CancelledError()])]),
])
def test_verifier_propagates_provider_and_grouped_cancellation(tmp_path, error):
    def interrupted(data):
        raise error

    with prepare_workload('ml_training', 3, 20, tmp_path, clock=Clock()) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        with pytest.raises(type(error)) as caught:
            run.capture(witness(b'1', 1), interrupted)
        assert caught.value is error


def test_verifier_propagates_explicitly_wrapped_asyncio_cancellation(tmp_path):
    wrapper = RuntimeError('verification interrupted')

    def interrupted(data):
        raise wrapper from asyncio.CancelledError()

    with prepare_workload('ml_training', 3, 20, tmp_path, clock=Clock()) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        with pytest.raises(RuntimeError) as caught:
            run.capture(witness(b'1', 1), interrupted)
        assert caught.value is wrapper


def test_capture_expiring_during_verification_is_not_accepted(tmp_path):
    clock = Clock()
    run = prepare_workload('inner_search', 1, 20, tmp_path, clock=clock)
    run.incumbent_artifact_path.write_bytes(b'1')
    def slow(data):
        clock.now = 11
        return 1.0
    assert run.capture(witness(b'1', 1), slow).status == 'stale'
    assert run.recover().score is None


@pytest.mark.parametrize('phase', ['before_read', 'before_verification', 'after_verification'])
def test_invalid_capture_clock_preserves_verified_snapshot(tmp_path, monkeypatch, phase):
    import libreevolve.core.workload_runner as runner

    clock = Clock()
    with prepare_workload('inner_search', 3, 20, tmp_path, clock=clock) as run:
        path = run.incumbent_artifact_path
        path.write_bytes(b'1')
        snapshot = run.capture(witness(b'1', 1), verify)
        assert snapshot.status == 'verified'

        path.write_bytes(b'2')
        read = runner.read_selected_artifact

        def read_candidate(*args, **kwargs):
            assert phase != 'before_read'
            result = read(*args, **kwargs)
            if phase == 'before_verification':
                clock.now = math.nan
            return result

        def score(data):
            if phase != 'after_verification':
                pytest.fail('verification started with an invalid clock')
            value = verify(data)
            clock.now = math.nan
            return value

        monkeypatch.setattr(runner, 'read_selected_artifact', read_candidate)
        if phase == 'before_read':
            clock.now = math.nan
        with pytest.raises(ValueError, match='clock must return a finite time'):
            run.capture(witness(b'2', 2), score)
        assert run.recover() == snapshot


@pytest.mark.parametrize('invalid', [math.nan, math.inf, -math.inf, True, None])
def test_recovery_rejects_invalid_clock_for_uncaptured_file(tmp_path, invalid):
    clock = Clock()
    with prepare_workload('ml_training', 3, 20, tmp_path, clock=clock) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        clock.now = invalid
        with pytest.raises(ValueError, match='clock must return a finite time'):
            run.recover()


@pytest.mark.parametrize('kind', ['inner_search', 'ml_training'])
def test_fractional_stage_deadline_rejects_capture_at_expiry(tmp_path, kind):
    clock = Clock()
    clock.now = 0.3
    with prepare_workload(kind, 1.0, 0.9, tmp_path, clock=clock) as run:
        assert run.deadline <= 0.9
        assert run.inner_time_budget_sec <= run.deadline - clock.now
        run.incumbent_artifact_path.write_bytes(b'1')
        clock.now = 0.9

        def forbidden(_):
            pytest.fail('expired capture reached verifier')

        assert run.capture(witness(b'1', 1), forbidden).status == 'stale'
        assert run.recover().status == 'stale'


@pytest.mark.parametrize('kind,budget,deadline', [
    ('custom', 1, 20), ('inner_search', 0, 20), ('inner_search', -1, 20),
    ('inner_search', math.inf, 20), ('inner_search', True, 20),
    ('inner_search', 1, 10), ('inner_search', 1, math.nan),
])
def test_invalid_preparation_has_no_side_effects(tmp_path, kind, budget, deadline):
    with pytest.raises(ValueError):
        prepare_workload(kind, budget, deadline, tmp_path, clock=Clock())
    assert list(tmp_path.iterdir()) == []


def test_bad_witness_and_verifier_scores_are_rejected(tmp_path):
    clock = Clock()
    run = prepare_workload('inner_search', 1, 20, tmp_path, clock=clock)
    run.incumbent_artifact_path.write_bytes(b'1')
    for item in [IncumbentWitness(-1, '0' * 64, 1),
                 IncumbentWitness(1, 'bad', 1),
                 IncumbentWitness(1, sha256(b'1').hexdigest(), math.nan)]:
        with pytest.raises(ValueError):
            run.capture(item, verify)
    assert run.capture(witness(b'1', 1), lambda _: math.nan).status == 'score_mismatch'


def test_failed_new_witness_preserves_last_verified_snapshot(tmp_path):
    clock = Clock()
    run = prepare_workload('inner_search', 3, 20, tmp_path, clock=clock)
    run.incumbent_artifact_path.write_bytes(b'1')
    run.capture(witness(b'1', 1), verify)
    run.incumbent_artifact_path.write_bytes(b'2')
    assert run.capture(witness(b'2', 3), verify).status == 'score_mismatch'
    clock.now = 13
    assert run.recover().data == b'1'


def test_file_changed_between_selection_and_read_is_rejected(tmp_path, monkeypatch):
    import libreevolve.core.workload_runner as runner

    clock = Clock()
    run = prepare_workload('inner_search', 3, 20, tmp_path, clock=clock)
    run.incumbent_artifact_path.write_bytes(b'1')
    read = runner.read_selected_artifact

    def changed(selection, **kwargs):
        path = run.incumbent_artifact_path
        modified = path.stat().st_mtime + 5
        path.write_bytes(b'2')
        os.utime(path, (modified, modified))
        return read(selection, **kwargs)

    monkeypatch.setattr(runner, 'read_selected_artifact', changed)
    assert run.capture(witness(b'1', 1), verify).status == 'partial'
    assert run.recover().data is None


def test_oversized_file_and_symlink_never_reach_verifier(tmp_path):
    clock = Clock()
    run = prepare_workload('inner_search', 3, 20, tmp_path, clock=clock, max_bytes=2)
    run.incumbent_artifact_path.write_bytes(b'123')
    def forbidden(_):
        pytest.fail('untrusted bytes reached verifier')
    assert run.capture(witness(b'12', 12), forbidden).status == 'partial'
    run.incumbent_artifact_path.unlink()
    target = tmp_path / 'target'
    target.write_bytes(b'12')
    run.incumbent_artifact_path.symlink_to(target)
    assert run.capture(witness(b'12', 12), forbidden).status == 'partial'


@pytest.mark.parametrize('replacement', ['symlink', 'directory', 'during_selection'])
def test_replaced_workload_directory_is_rejected(tmp_path, monkeypatch, replacement):
    import libreevolve.core.workload_runner as runner

    run = prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock())
    root = run.incumbent_artifact_path.parent
    old = tmp_path / 'old'
    old.mkdir()
    (old / 'incumbent').write_bytes(b'1')

    def replace():
        root.rename(tmp_path / 'original')
        if replacement == 'directory':
            old.rename(root)
        else:
            root.symlink_to(old, target_is_directory=True)

    if replacement == 'during_selection':
        select = runner.select_artifact_sources
        def redirected(*args, **kwargs):
            replace()
            return select(*args, **kwargs)
        monkeypatch.setattr(runner, 'select_artifact_sources', redirected)
    else:
        replace()
    def forbidden(_):
        pytest.fail('redirected bytes reached verifier')
    assert run.capture(witness(b'1', 1), forbidden).status == 'partial'
    assert run.recover().data is None


@pytest.mark.skipif(os.name == 'nt', reason='POSIX descriptor and unlink semantics')
def test_deleted_directory_is_pinned_until_close(tmp_path):
    run = prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock())
    root = run.incumbent_artifact_path.parent
    handle = run._directory_handle
    identity = os.fstat(handle)
    root.rmdir()
    assert os.fstat(handle).st_ino == identity.st_ino
    root.mkdir()
    assert (root.stat().st_dev, root.stat().st_ino) != (identity.st_dev, identity.st_ino)
    (root / 'incumbent').write_bytes(b'1')
    assert run.capture(witness(b'1', 1), verify).status == 'partial'
    run.close()
    run.close()
    with pytest.raises(OSError):
        os.fstat(handle)
    with pytest.raises(ValueError, match='closed'):
        run.capture(witness(b'1', 1), verify)


def test_context_manager_closes_budget(tmp_path):
    with prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock()) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        assert run.capture(witness(b'1', 1), verify).status == 'verified'
    assert run.recover().data == b'1'
    with pytest.raises(ValueError, match='closed'):
        run.capture(witness(b'1', 1), verify)


@pytest.mark.parametrize('error', [CancelledError(), asyncio.CancelledError(), KeyboardInterrupt()])
def test_context_exit_preserves_interruption_when_close_fails(tmp_path, monkeypatch, error):
    import libreevolve.core.workload_runner as runner

    close = runner._close_directory
    closed = []

    def failing_close(handle):
        close(handle)
        closed.append(handle)
        raise OSError('close failed')

    def interrupted(_):
        raise error

    with pytest.raises(type(error)) as caught:
        with prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock()) as run:
            run.incumbent_artifact_path.write_bytes(b'1')
            monkeypatch.setattr(runner, '_close_directory', failing_close)
            run.capture(witness(b'1', 1), interrupted)
    assert caught.value is error
    assert len(closed) == 1
    assert run._directory_handle is None


def test_context_exit_propagates_close_failure_on_success(tmp_path, monkeypatch):
    import libreevolve.core.workload_runner as runner

    close = runner._close_directory
    error = OSError('close failed')

    def failing_close(handle):
        close(handle)
        raise error

    with pytest.raises(OSError) as caught:
        with prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock()) as run:
            monkeypatch.setattr(runner, '_close_directory', failing_close)
    assert caught.value is error
    assert run._directory_handle is None


def test_expired_capture_tracks_missing_and_late_incumbent(tmp_path):
    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock) as run:
        clock.now = run.deadline
        def forbidden(_):
            pytest.fail('expired capture reached verifier')

        assert run.capture(witness(b'1', 1), forbidden).status == 'absent'
        assert run.recover().status == 'absent'
        run.incumbent_artifact_path.write_bytes(b'1')
        assert run.recover().status == 'stale'
        assert run.capture(witness(b'1', 1), forbidden).status == 'stale'
        run.incumbent_artifact_path.unlink()
        assert run.recover().status == 'absent'


def test_uncaptured_file_is_partial_until_expiry(tmp_path):
    clock = Clock()
    with prepare_workload('ml_training', 1, 20, tmp_path, clock=clock) as run:
        assert run.capture(witness(b'123', 123), verify).status == 'absent'
        run.incumbent_artifact_path.write_bytes(b'1')
        assert run.recover().status == 'partial'
        clock.now = run.deadline
        assert run.recover().status == 'stale'


@pytest.mark.parametrize('problem', ['denied', 'replaced', 'during_selection', 'symlink'])
def test_unusable_destination_is_partial_even_after_expiry(tmp_path, monkeypatch, problem):
    import libreevolve.core.workload_runner as runner

    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock) as run:
        path = run.incumbent_artifact_path
        root = path.parent

        def replace():
            root.rename(tmp_path / 'original')
            root.mkdir()

        if problem == 'denied':
            scan = os.scandir
            def denied(directory):
                if directory == root:
                    raise PermissionError('inaccessible')
                return scan(directory)
            monkeypatch.setattr(os, 'scandir', denied)
        elif problem == 'during_selection':
            select = runner.select_artifact_sources
            def redirected(*args, **kwargs):
                replace()
                return select(*args, **kwargs)
            monkeypatch.setattr(runner, 'select_artifact_sources', redirected)
        elif problem == 'replaced':
            replace()
            path.write_bytes(b'1')
        else:
            path.symlink_to(tmp_path / 'missing')

        assert run.recover().status == 'partial'
        clock.now = run.deadline
        assert run.recover().status == 'partial'
        assert run.capture(witness(b'1', 1), verify).status == 'partial'


def test_closed_budget_ignores_late_file(tmp_path):
    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock) as run:
        assert run.capture(witness(b'1', 1), verify).status == 'absent'
    clock.now = run.deadline
    run.incumbent_artifact_path.write_bytes(b'1')
    assert run.recover().status == 'absent'


def test_verified_snapshot_survives_missing_file_at_expiry(tmp_path):
    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        snapshot = run.capture(witness(b'1', 1), verify)
        run.incumbent_artifact_path.unlink()
        clock.now = run.deadline
        assert run.capture(witness(b'1', 1), verify).status == 'absent'
        assert run.recover() == snapshot


@pytest.mark.parametrize('elapsed,expected', [(2, 3), (5, None), (6, None)])
def test_allocation_time_reduces_allowance_or_cleans_up(tmp_path, monkeypatch, elapsed, expected):
    import libreevolve.core.workload_runner as runner

    clock = Clock()
    mkdtemp = runner.tempfile.mkdtemp
    def slow_mkdtemp(**kwargs):
        result = mkdtemp(**kwargs)
        clock.now += elapsed
        return result
    monkeypatch.setattr(runner.tempfile, 'mkdtemp', slow_mkdtemp)
    if expected is None:
        with pytest.raises(ValueError, match='no remaining time'):
            prepare_workload('inner_search', 10, 15, tmp_path, clock=clock)
        assert list(tmp_path.iterdir()) == []
    else:
        run = prepare_workload('inner_search', 10, 15, tmp_path, clock=clock)
        assert run.inner_time_budget_sec == expected
        assert run.deadline == 15


@pytest.mark.parametrize('reported,computed', [
    (2**53 + 1, np.float64(2**53)),
    (np.float64(2**53), 2**53 + 1),
])
def test_rounded_score_preserves_verified_snapshot(tmp_path, reported, computed):
    with prepare_workload('ml_training', 3, 20, tmp_path, clock=Clock()) as run:
        path = run.incumbent_artifact_path
        path.write_bytes(b'1')
        snapshot = run.capture(witness(b'1', 1), verify)
        assert snapshot.status == 'verified'

        path.write_bytes(b'2')
        result = run.capture(witness(b'2', reported), lambda _: computed)
        assert result.status == 'score_mismatch'
        assert run.recover() == snapshot


class Count(int):
    pass


@pytest.mark.parametrize('score,expected_type', [(np.float64(2**53), float), (Count(2**53 + 1), int)])
def test_matching_score_is_retained_as_builtin(tmp_path, score, expected_type):
    with prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock()) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        result = run.capture(witness(b'1', int(score)), lambda _: score)
        assert result.status == 'verified'
        assert type(result.score) is expected_type
        assert result.score == int(score)


def test_exact_integer_scores_and_overflow_are_handled(tmp_path):
    run = prepare_workload('inner_search', 3, 20, tmp_path, clock=Clock())
    run.incumbent_artifact_path.write_bytes(b'1')
    large = 9007199254740993
    result = run.capture(witness(b'1', large), lambda _: large)
    assert result.score == large
    assert type(result.score) is int
    assert run.capture(witness(b'1', 1), lambda _: 10**400).status == 'score_mismatch'
    with pytest.raises(ValueError, match='invalid incumbent witness'):
        run.capture(witness(b'1', 10**400), lambda _: 10**400)
    assert run.recover() == result


@pytest.mark.parametrize('change', ['replace', 'rewrite'])
def test_failed_capture_applies_only_to_unchanged_incumbent(tmp_path, change):
    clock = Clock()
    with prepare_workload('inner_search', 3, 20, tmp_path, clock=clock) as run:
        path = run.incumbent_artifact_path
        path.write_bytes(b'1')
        failed = run.capture(witness(b'1', 2), verify)
        assert failed.status == 'score_mismatch'
        assert run.recover() == failed

        if change == 'replace':
            replacement = tmp_path / 'replacement'
            replacement.write_bytes(b'2')
            replacement.replace(path)
        else:
            modified = path.stat().st_mtime + 5
            path.write_bytes(b'2')
            os.utime(path, (modified, modified))

        assert run.recover().status == 'partial'
        clock.now = run.deadline
        assert run.recover().status == 'stale'


def test_unselectable_capture_does_not_describe_later_file(tmp_path):
    clock = Clock()
    with prepare_workload('ml_training', 1, 20, tmp_path, clock=clock) as run:
        path = run.incumbent_artifact_path
        path.mkdir()
        assert run.capture(witness(b'1', 1), verify).status == 'partial'
        path.rmdir()
        path.write_bytes(b'1')
        clock.now = run.deadline
        assert run.recover().status == 'stale'


def test_read_crossing_deadline_skips_verifier(tmp_path, monkeypatch):
    import libreevolve.core.workload_runner as runner

    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock) as run:
        run.incumbent_artifact_path.write_bytes(b'1')
        read = runner.read_selected_artifact

        def slow_read(*args, **kwargs):
            result = read(*args, **kwargs)
            assert result.ok
            clock.now = 11.1
            return result

        def forbidden(_):
            pytest.fail('verification started after expiry')

        monkeypatch.setattr(runner, 'read_selected_artifact', slow_read)
        clock.now = 10.9
        assert run.capture(witness(b'1', 1), forbidden).status == 'stale'


@pytest.mark.parametrize('reported,reason', [(b'1', 'score_mismatch'), (b'2', 'stale')])
def test_recovery_checks_bytes_even_when_timestamps_collide(tmp_path, monkeypatch, reported, reason):
    import libreevolve.core.artifact_source_identity as artifacts

    # Simulate a single filesystem timestamp tick for selection and descriptor checks.
    name = '_windows_handle_identity' if os.name == 'nt' else '_identity_snapshot'
    snapshot = getattr(artifacts, name)

    def same_tick(*args, **kwargs):
        identity = snapshot(*args, **kwargs)
        if not identity['directory']:
            identity.update(mtime_ns=1, ctime_ns=1)
        return identity

    monkeypatch.setattr(artifacts, name, same_tick)
    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock, max_bytes=1) as run:
        path = run.incumbent_artifact_path
        path.write_bytes(b'1')
        failed = run.capture(witness(reported, 2), verify)
        assert failed.status == reason
        assert run.recover() == failed
        path.write_bytes(b'2')
        assert run.recover().status == 'partial'
        clock.now = run.deadline
        assert run.recover().status == 'stale'


def test_unreadable_capture_has_no_digest_to_reuse(tmp_path):
    clock = Clock()
    with prepare_workload('inner_search', 1, 20, tmp_path, clock=clock, max_bytes=1) as run:
        run.incumbent_artifact_path.write_bytes(b'12')
        assert run.capture(witness(b'1', 1), verify).status == 'partial'
        clock.now = run.deadline
        assert run.recover().status == 'stale'


@pytest.mark.parametrize('interruption', [asyncio.CancelledError, KeyboardInterrupt])
@pytest.mark.parametrize('cleanup_error', [None, 'close', 'rmdir'])
def test_interrupted_allocation_releases_directory(tmp_path, monkeypatch, interruption, cleanup_error):
    import libreevolve.core.workload_runner as runner

    owner, name = (runner, '_windows_close_handle') if os.name == 'nt' else (os, 'close')
    close = getattr(owner, name)
    rmdir = runner.Path.rmdir
    closed = []
    error = interruption()
    calls = 0

    def record_close(handle):
        close(handle)
        closed.append(handle)
        if cleanup_error == 'close':
            raise OSError('close failed')

    def remove(path):
        rmdir(path)
        if cleanup_error == 'rmdir':
            raise OSError('removal failed')

    def clock():
        nonlocal calls
        calls += 1
        if calls == 1:
            return 10
        patch.setattr(owner, name, record_close)
        patch.setattr(runner.Path, 'rmdir', remove)
        raise error

    with monkeypatch.context() as patch, pytest.raises(interruption) as caught:
        prepare_workload('inner_search', 3, 20, tmp_path, clock=clock)
    assert caught.value is error
    assert len(closed) == 1
    if os.name != 'nt':
        with pytest.raises(OSError):
            os.fstat(closed[0])
    assert list(tmp_path.iterdir()) == []
