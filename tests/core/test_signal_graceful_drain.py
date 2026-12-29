"""Exercise CLI cancellation by calling scoped handlers, never sending signals."""

import signal
import threading
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

import libreevolve.cli as cli
import libreevolve.core.loop as loop
from libreevolve.core.evolve_resume import EvolveDispatchIntentLog, load_evolve_resume_bundle
from libreevolve.core.jsonl import iter_strict_jsonl_objects
from tests.core.test_loop import (
    TO_2, TO_3, WAIT, _FakeLLM, _GatedEvaluate, _async, _config, _problem,
    _rows, _runtime,
)


def _request(signum):
    handler = signal.getsignal(signum)
    assert callable(handler)
    handler(signum, None)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("submitted", [1, 2], ids=["partial-generation", "last-generation"])
def test_cli_drains_submitted_evaluations(tmp_path, signum, submitted):
    prepared = cli._PreparedRun(_problem(tmp_path), _config(tmp_path, "drain", **_async()), [])
    llm = _FakeLLM([TO_3, TO_2])
    original_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    started = threading.Event()
    release = threading.Event()

    def wait_for_signal(code):
        if code == "x=3\n":
            started.set()
            assert release.wait(WAIT)

    gate = _GatedEvaluate(before=wait_for_signal)
    submit = loop.AsyncEvaluationWindow.submit
    release_next = loop.AsyncEvaluationWindow.release_next

    def cancel():
        try:
            assert started.wait(WAIT)
            _request(signum)
            _request(signal.SIGINT)  # The first request wins during shutdown.
        finally:
            release.set()

    def on_submit(window, *args, **kwargs):
        item = submit(window, *args, **kwargs)
        if submitted == 1:
            cancel()  # Stop before the next proposal.
        return item

    def on_release(window):
        if submitted == 2 and not release.is_set():
            cancel()  # Already draining the last generation.
        return release_next(window)

    with (
        patch.object(cli, "_prepare_run", return_value=prepared),
        patch.object(cli, "_preflight_llm_backends_if_needed"),
        patch.object(loop, "build_llm", return_value=llm),
        patch.object(loop.CascadeEvaluator, "evaluate", autospec=True, side_effect=gate),
        patch.object(loop.AsyncEvaluationWindow, "submit", on_submit),
        patch.object(loop.AsyncEvaluationWindow, "release_next", on_release),
    ):
        result = CliRunner().invoke(cli.cli, ["run", str(tmp_path), "--controller-checkpoint"])

    assert result.exit_code == 128 + signum, (result.output, result.exception)
    assert "Cancelled" in result.output
    assert all(signal.getsignal(sig) is old for sig, old in original_handlers.items())
    assert loop.run_cancel_signal.get()() is None
    assert len(llm.prompts) == submitted
    run_dir = prepared.run_dir
    runtime = _runtime(run_dir)
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["exception_type"] == "RunCancelledError"
    assert runtime["abort"]["keyboard_interrupt"] is True
    assert signum.name in runtime["abort"]["message"]
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True
    window = runtime["async_evaluation_window"]
    assert window["pending_count"] == 0
    assert window["released_count"] == submitted
    assert runtime["consumed"]["evaluations"] == 1 + submitted
    assert [row["fitness"] for row in _rows(run_dir, "history.jsonl")] == [0.25, 0.6, 1.0][:submitted + 1]
    best = (run_dir / "best_workspace" / "main.py").read_text(encoding="utf-8")
    assert best == ("x=3\n" if submitted == 1 else "x=2\n")
    for stream in run_dir.rglob("*.jsonl"):
        assert not stream.stat().st_size or stream.read_bytes().endswith(b"\n")
        list(iter_strict_jsonl_objects(stream))

    bundle = load_evolve_resume_bundle(run_dir)
    assert bundle.start_step == runtime["evolve_controller_checkpoint"]["last_next_step"]
    if submitted == 1:
        assert bundle.start_step == 0
        assert bundle.uncertain_charges["evaluations"] == 1
        assert bundle.uncertain_charges["llm_calls"] == 1
    else:
        assert bundle.start_step == 2
        assert bundle.generations_completed == 1
        assert not any(bundle.uncertain_charges.values())


def test_cancel_after_mutation_intent_skips_dispatch_but_keeps_reservation(tmp_path):
    config = _config(tmp_path, "intent")
    llm = _FakeLLM([TO_2])
    record = EvolveDispatchIntentLog.record_llm_request

    def cancel_after_record(log, **kwargs):
        record(log, **kwargs)
        _request(signal.SIGTERM)

    with (
        patch.object(loop, "build_llm", return_value=llm),
        patch.object(EvolveDispatchIntentLog, "record_llm_request", cancel_after_record),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError) as caught,
    ):
        loop.evolve(_problem(tmp_path), config, controller_checkpoint=True)

    assert caught.value.signum == signal.SIGTERM
    assert llm.prompts == []
    run_dir = tmp_path / "runs" / "intent"
    runtime = _runtime(run_dir)
    assert runtime["status"] == "aborted"
    assert runtime["consumed"]["llm_calls"] == 0
    bundle = load_evolve_resume_bundle(run_dir)
    assert bundle.start_step == 0
    assert bundle.uncertain_charges["llm_calls"] == 1
    assert bundle.uncertain_charges["llm_provider_attempts"] == 1
    assert bundle.uncertain_charges["evaluations"] == 0


def test_cli_restores_handlers_before_progress_join(tmp_path):
    config = _config(tmp_path, "progress", max_evaluations=1)
    prepared = cli._PreparedRun(_problem(tmp_path), config, [])
    previous = Mock()
    handlers = {signal.SIGTERM: previous, signal.SIGINT: signal.default_int_handler}

    def install(signum, handler):
        old = handlers[signum]
        handlers[signum] = handler
        return old

    with (
        patch.object(cli, "_prepare_run", return_value=prepared),
        patch.object(cli, "_preflight_llm_backends_if_needed"),
        patch.object(loop, "build_llm", return_value=_FakeLLM([])),
        patch.object(signal, "getsignal", handlers.get),
        patch.object(signal, "signal", install),
        patch("libreevolve.alpha_progress.threading") as progress,
    ):
        progress.Thread.return_value.join.side_effect = lambda **kw: _request(signal.SIGTERM)
        result = CliRunner().invoke(cli.cli, ["run", str(tmp_path), "--progress"])

    previous.assert_called_once_with(signal.SIGTERM, None)
    assert result.exit_code == 0, (result.output, result.exception)
    assert _runtime(prepared.run_dir)["status"] == "completed"


def test_cli_export_cancel_after_seed_budget_stop_skips_checkpoint(tmp_path):
    problem = _problem(tmp_path)
    problem.initial_programs.append("x=2\n")
    config = _config(tmp_path, "partial-seeds", max_evaluations=1)
    prepared = cli._PreparedRun(problem, config, [])
    export = loop.export_best_artifacts

    def on_export(*args, **kwargs):
        _request(signal.SIGTERM)
        return export(*args, **kwargs)

    with (
        patch.object(cli, "_prepare_run", return_value=prepared),
        patch.object(cli, "_preflight_llm_backends_if_needed"),
        patch.object(loop, "build_llm", return_value=_FakeLLM([])),
        patch.object(loop, "export_best_artifacts", on_export),
    ):
        result = CliRunner().invoke(cli.cli, ["run", str(tmp_path), "--controller-checkpoint"])

    assert result.exit_code == 143, (result.output, result.exception)
    runtime = _runtime(prepared.run_dir)
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["exception_type"] == "RunCancelledError"
    assert runtime["consumed"]["evaluations"] == 1
    assert runtime["best_artifact_export"]["status"] == "completed"
    checkpoint = runtime["evolve_controller_checkpoint"]
    assert checkpoint["checkpoints_written"] == 0
    assert not (prepared.run_dir / checkpoint["path"]).exists()


@pytest.mark.parametrize("site", ["export", "manifest"])
def test_cli_cancellation_during_final_writes(tmp_path, site):
    config = _config(tmp_path, "final", proposals_per_generation=1)
    prepared = cli._PreparedRun(_problem(tmp_path), config, [])
    export = loop.export_best_artifacts
    persist = loop.ProgramDatabase.update_manifest_runtime

    def on_export(*args, **kwargs):
        if site == "export":
            _request(signal.SIGINT)
        return export(*args, **kwargs)

    def on_manifest(db, runtime):
        persist(db, runtime)
        if site == "manifest" and runtime["status"] == "completed":
            _request(signal.SIGINT)

    with (
        patch.object(cli, "_prepare_run", return_value=prepared),
        patch.object(cli, "_preflight_llm_backends_if_needed"),
        patch.object(loop, "build_llm", return_value=_FakeLLM([TO_2])),
        patch.object(loop, "export_best_artifacts", on_export),
        patch.object(loop.ProgramDatabase, "update_manifest_runtime", on_manifest),
    ):
        result = CliRunner().invoke(cli.cli, ["run", str(tmp_path), "--controller-checkpoint"])

    assert result.exit_code == 130, (result.output, result.exception)
    runtime = _runtime(prepared.run_dir)
    assert runtime["status"] == runtime["stop_reason"] == "aborted"
    assert runtime["abort"]["exception_type"] == "RunCancelledError"
    assert runtime["best_artifact_export"]["status"] == "completed"
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True
    assert load_evolve_resume_bundle(prepared.run_dir).start_step == 1


@pytest.mark.parametrize("site", ["worker", "checkpoint"])
@pytest.mark.parametrize("cancel", [True, False])
def test_failure_at_normal_barrier_preserves_pending_signal(tmp_path, site, cancel):
    config = _config(tmp_path, "barrier", max_generations=2, proposals_per_generation=1, **_async())
    failure = RuntimeError(f"{site} unavailable")
    release = loop.AsyncEvaluationWindow.release_next
    write = loop.EvolveCheckpointRecorder.write

    def worker(code):
        if site == "worker":
            raise failure

    def on_release(window):
        if site == "worker" and cancel:
            _request(signal.SIGTERM)
        return release(window)

    def on_checkpoint(recorder, **kwargs):
        if site == "checkpoint" and kwargs["generations_completed"] == 1:
            if cancel:
                _request(signal.SIGTERM)
            raise failure
        return write(recorder, **kwargs)

    gate = _GatedEvaluate(before=worker)
    with (
        patch.object(loop, "build_llm", return_value=_FakeLLM([TO_2])),
        patch.object(loop.CascadeEvaluator, "evaluate", autospec=True, side_effect=gate),
        patch.object(loop.AsyncEvaluationWindow, "release_next", on_release),
        patch.object(loop.EvolveCheckpointRecorder, "write", on_checkpoint),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError if cancel else RuntimeError) as caught,
    ):
        loop.evolve(_problem(tmp_path), config, controller_checkpoint=True)

    if cancel:
        assert caught.value.signum == signal.SIGTERM
        assert str(failure) in caught.value.__notes__[0]
    else:
        assert caught.value is failure
    run_dir = tmp_path / "runs" / "barrier"
    runtime = _runtime(run_dir)
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["exception_type"] == type(caught.value).__name__
    bundle = load_evolve_resume_bundle(run_dir)
    assert bundle.start_step == 0
    assert bundle.uncertain_charges["evaluations"] == bundle.uncertain_charges["llm_calls"] == 1


def test_serial_interrupt_records_result_without_opting_into_checkpoints(tmp_path):
    config = _config(tmp_path, "serial", max_generations=2)
    llm = _FakeLLM([TO_2])
    gate = _GatedEvaluate(before=lambda code: _request(signal.SIGINT))
    with (
        patch.object(loop, "build_llm", return_value=llm),
        patch.object(loop.CascadeEvaluator, "evaluate", autospec=True, side_effect=gate),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError),
    ):
        loop.evolve(_problem(tmp_path), config)

    run_dir = tmp_path / "runs" / "serial"
    assert len(llm.prompts) == 1
    assert _runtime(run_dir)["status"] == "aborted"
    assert (run_dir / "best_workspace" / "main.py").read_text(encoding="utf-8") == "x=2\n"
    assert not (run_dir / "checkpoints").exists()


def test_seed_interrupt_survives_checkpoint_and_manifest_failures(tmp_path):
    config = _config(tmp_path, "failed-save")
    evaluate = loop.CascadeEvaluator.evaluate
    saved = []

    def interrupt_seed(*args, **kwargs):
        _request(signal.SIGTERM)
        return evaluate(*args, **kwargs)

    def failed_abort(*args, **kwargs):
        saved.append(args[5])
        _request(signal.SIGINT)
        raise OSError("manifest unavailable")

    with (
        patch.object(loop, "build_llm", return_value=_FakeLLM([TO_2])),
        patch.object(loop.CascadeEvaluator, "evaluate", interrupt_seed),
        patch.object(loop.EvolveCheckpointRecorder, "write", side_effect=OSError("checkpoint unavailable")),
        patch.object(loop, "_write_aborted_runtime", failed_abort),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError) as caught,
    ):
        loop.evolve(_problem(tmp_path), config, controller_checkpoint=True)

    assert caught.value is saved[0]
    assert caught.value.signum == signal.SIGTERM
    assert len(caught.value.__notes__) == 2
    assert "checkpoint unavailable" in caught.value.__notes__[0]
    assert "manifest unavailable" in caught.value.__notes__[1]


@pytest.mark.parametrize("site", ["validate", "preflight", "database"])
def test_setup_failure_after_signal_is_cancelled_without_claiming_saved_state(tmp_path, site):
    prepared = cli._PreparedRun(_problem(tmp_path), _config(tmp_path, "setup"), [])

    def fail(*args, **kwargs):
        _request(signal.SIGTERM)
        raise RuntimeError("setup failed")

    target = {
        "validate": (type(prepared.config), "validate"),
        "preflight": (loop, "preflight_evaluator_contracts"),
        "database": (loop, "ProgramDatabase"),
    }[site]
    with (
        patch.object(cli, "_prepare_run", return_value=prepared),
        patch.object(cli, "_preflight_llm_backends_if_needed"),
        patch.object(*target, side_effect=fail),
    ):
        result = CliRunner().invoke(cli.cli, ["run", str(tmp_path)])

    assert result.exit_code == 143, (result.output, result.exception)
    assert "Cancelled" in result.output
    assert "Inspect saved state" not in result.output
    assert not prepared.run_dir.exists()


@pytest.mark.parametrize("pipeline", ["window", "lookahead"])
@pytest.mark.parametrize("signal_at", ["drain", "barrier"])
def test_failed_worker_does_not_discard_later_success(tmp_path, pipeline, signal_at):
    options = _async()
    if pipeline == "lookahead":
        options["async_generation_window"] = 2
    config = _config(tmp_path, "settle", **options)
    llm = _FakeLLM([TO_3, TO_2])
    failure = RuntimeError("first worker failed")
    second_started = threading.Event()
    release_second = threading.Event()

    def worker(code):
        if code == "x=3\n":
            raise failure
        second_started.set()
        assert release_second.wait(WAIT)

    gate = _GatedEvaluate(before=worker)
    submit = loop.AsyncEvaluationWindow.submit if pipeline == "window" else loop.CrossGenerationLookahead.submit
    release = loop.AsyncEvaluationWindow.release_next if pipeline == "window" else loop.CrossGenerationLookahead._release_head
    count = 0

    def on_submit(obj, *args, **kwargs):
        nonlocal count
        result = submit(obj, *args, **kwargs)
        count += 1
        if count == 2 and signal_at == "drain":
            assert second_started.wait(WAIT)
            _request(signal.SIGTERM)
            release_second.set()
        return result

    def on_release(obj):
        if signal_at == "barrier" and not release_second.is_set():
            assert second_started.wait(WAIT)
            _request(signal.SIGTERM)
            release_second.set()
        return release(obj)

    cls = loop.AsyncEvaluationWindow if pipeline == "window" else loop.CrossGenerationLookahead
    release_name = "release_next" if pipeline == "window" else "_release_head"
    with (
        patch.object(loop, "build_llm", return_value=llm),
        patch.object(loop.CascadeEvaluator, "evaluate", autospec=True, side_effect=gate),
        patch.object(cls, "submit", on_submit),
        patch.object(cls, release_name, on_release),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError) as caught,
    ):
        loop.evolve(_problem(tmp_path), config)

    assert caught.value.signum == signal.SIGTERM
    assert any("first worker failed" in note for note in caught.value.__notes__)
    run_dir = tmp_path / "runs" / "settle"
    assert [row["fitness"] for row in _rows(run_dir, "history.jsonl")] == [0.25, 1.0]
    assert (run_dir / "best_workspace" / "main.py").read_text() == "x=2\n"
    assert _runtime(run_dir)["status"] == "aborted"


@pytest.mark.parametrize("pipeline", ["window", "lookahead"])
def test_signal_during_failure_cleanup_settles_pending_work(tmp_path, pipeline):
    options = _async()
    if pipeline == "lookahead":
        options["async_generation_window"] = 2
    config = _config(tmp_path, "late-cleanup", **options)
    started = threading.Event()
    release_worker = threading.Event()
    failure = RuntimeError("first worker failed")

    def worker(code):
        if code == "x=3\n":
            raise failure
        started.set()
        assert release_worker.wait(WAIT)

    cls = loop.AsyncEvaluationWindow if pipeline == "window" else loop.CrossGenerationLookahead
    name = "release_next" if pipeline == "window" else "_release_head"
    release = getattr(cls, name)
    calls = 0

    def on_release(obj):
        nonlocal calls
        calls += 1
        if calls == 2:
            assert started.wait(WAIT)
            _request(signal.SIGTERM)
            release_worker.set()
        return release(obj)

    with (
        patch.object(loop, "build_llm", return_value=_FakeLLM([TO_3, TO_2])),
        patch.object(loop.CascadeEvaluator, "evaluate", autospec=True, side_effect=_GatedEvaluate(before=worker)),
        patch.object(cls, name, on_release),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError) as caught,
    ):
        loop.evolve(_problem(tmp_path), config)

    assert caught.value.signum == signal.SIGTERM
    assert any("first worker failed" in note for note in caught.value.__notes__)
    run_dir = tmp_path / "runs" / "late-cleanup"
    assert [row["fitness"] for row in _rows(run_dir, "history.jsonl")] == [0.25, 1.0]
    assert (run_dir / "best_workspace" / "main.py").read_text() == "x=2\n"
    abort = _runtime(run_dir)["abort"]
    assert abort["exception_type"] == "RunCancelledError"
    assert "SIGTERM" in abort["message"]


@pytest.mark.parametrize("site", ["export", "manifest"])
def test_signal_during_failure_artifact_writes_updates_abort(tmp_path, site):
    config = _config(tmp_path, "late-write", proposals_per_generation=1)
    failure = RuntimeError("worker failed")
    export = loop.export_best_artifacts
    persist = loop.ProgramDatabase.update_manifest_runtime
    requested = False

    def request_once():
        nonlocal requested
        if not requested:
            requested = True
            _request(signal.SIGTERM)

    def on_export(*args, **kwargs):
        if site == "export":
            request_once()
        return export(*args, **kwargs)

    def on_manifest(db, runtime):
        persist(db, runtime)
        if site == "manifest" and runtime["status"] == "aborted":
            request_once()

    def worker(code):
        raise failure

    with (
        patch.object(loop, "build_llm", return_value=_FakeLLM([TO_2])),
        patch.object(loop.CascadeEvaluator, "evaluate", autospec=True, side_effect=_GatedEvaluate(before=worker)),
        patch.object(loop, "export_best_artifacts", on_export),
        patch.object(loop.ProgramDatabase, "update_manifest_runtime", on_manifest),
        cli._run_signals(),
        pytest.raises(loop.RunCancelledError) as caught,
    ):
        loop.evolve(_problem(tmp_path), config)

    assert requested
    assert caught.value.signum == signal.SIGTERM
    abort = _runtime(tmp_path / "runs" / "late-write")["abort"]
    assert abort["exception_type"] == "RunCancelledError"
    assert "SIGTERM" in abort["message"]
