import asyncio
import json
import threading
import traceback
from concurrent.futures import CancelledError, ThreadPoolExecutor

import pytest

from libreevolve.core.plugin_failures import PluginFailureBoundary
from libreevolve.llm.adapter_contract import ProviderAdapterError, ProviderErrorKind
from libreevolve.llm.anthropic import AnthropicCancelledError
from libreevolve.llm.codex_cli import CodexCLIBackend, _communicate_cancellable
from libreevolve.llm.live_cancellation import ProviderCallCancelled, ProviderCancelToken, ProviderFailureReason
from libreevolve.llm.ollama import OllamaCallCancelledError


def fail(message="failure"):
    raise RuntimeError(message)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_default_propagates_original_without_side_effects(tmp_path):
    boundary = PluginFailureBoundary([object()], run_dir=tmp_path)
    error = RuntimeError("original")

    def hook():
        raise error

    with pytest.raises(RuntimeError) as caught:
        boundary.invoke(0, "on_run_start", hook)
    assert caught.value is error
    assert boundary.active_slots == (0,)
    assert boundary.quarantined_slots == ()
    assert not list(tmp_path.iterdir())


def test_threshold_across_hooks_and_independent_identical_plugins(tmp_path):
    class Plugin:
        pass

    boundary = PluginFailureBoundary([Plugin(), Plugin()], policy="isolate", max_failures=2, run_dir=tmp_path)
    assert boundary.invoke(0, "on_run_start", fail).status == "failed"
    assert boundary.invoke(1, "on_run_start", lambda: None).status == "success"
    result = boundary.invoke(0, "on_generation_end", fail)
    assert result.status == "failed"
    assert boundary.active_slots == (1,)
    assert boundary.quarantined_slots == (0,)
    for _ in range(3):
        assert boundary.invoke(0, "on_run_end", lambda: pytest.fail("called")).status == "skipped"
    assert boundary.invoke(1, "on_run_end", lambda: 42).value == 42
    records = rows(tmp_path / "plugin_failures.jsonl")
    assert [(r["slot"], r["hook"], r["failure_count"], r["quarantined"]) for r in records] == [
        (0, "on_run_start", 1, False), (0, "on_generation_end", 2, True)
    ]


def test_diagnostics_do_not_retain_error_text(tmp_path):
    boundary = PluginFailureBoundary([object()], policy="isolate", run_dir=tmp_path)
    secret = "password=hunter2 " + "z" * 10000  # pragma: allowlist secret
    boundary.invoke(0, "on_run_start", lambda: fail(secret))
    text = (tmp_path / "plugin_failures.jsonl").read_text()
    assert "hunter2" not in text and "z" * 100 not in text
    assert len(text) < 1024
    assert rows(tmp_path / "plugin_failures.jsonl")[0]["error"] == "[REDACTED]"


@pytest.mark.parametrize("error", [
    ProviderAdapterError(ProviderErrorKind.CANCELLED, "stopped"),
    ExceptionGroup("hook", [RuntimeError(), ExceptionGroup("child", [
        ProviderAdapterError(ProviderErrorKind.CANCELLED, "stopped"),
    ])]),
    KeyboardInterrupt(),
    SystemExit(),
    asyncio.CancelledError(),
    CancelledError(),
    AnthropicCancelledError("cancelled"),
    OllamaCallCancelledError("cancelled"),
    ExceptionGroup("hook", [RuntimeError(), ExceptionGroup("child", [CancelledError()])]),
    ExceptionGroup("hook", [ExceptionGroup("child", [
        ProviderCallCancelled("cancelled", reason=ProviderFailureReason.CANCELLED_INTERRUPT),
    ])]),
])
def test_interruption_propagates_without_state_or_log(tmp_path, error):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)

    def hook():
        raise error

    with pytest.raises(type(error)) as caught:
        boundary.invoke(0, "on_run_start", hook)
    assert caught.value is error
    assert boundary.active_slots == (0,)
    assert boundary.quarantined_slots == ()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested-group"])
@pytest.mark.parametrize("cancel_type", [CancelledError, asyncio.CancelledError], ids=["futures", "asyncio"])
def test_explicitly_wrapped_cancellation_propagates_without_state_or_log(tmp_path, nested, cancel_type):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)
    cancellation = cancel_type("stopped")
    wrapper = RuntimeError("hook interrupted")
    error: Exception = wrapper
    if nested:
        wrapper.__cause__ = cancellation
        error = ExceptionGroup("hook", [ValueError(), ExceptionGroup("child", [wrapper])])

    def hook():
        if nested:
            raise error
        raise wrapper from cancellation

    with pytest.raises(type(error)) as caught:
        boundary.invoke(0, "on_run_start", hook)

    assert caught.value is error
    assert boundary.active_slots == (0,)
    assert boundary.quarantined_slots == ()
    result = boundary.invoke(0, "on_run_end", lambda: 42)
    assert result.status == "success"
    assert result.value == 42
    assert not list(tmp_path.iterdir())


def test_ordinary_cyclic_cause_chain_counts_as_one_failure(tmp_path):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)
    error = RuntimeError("hook failed")
    cause = ValueError("cause")
    error.__cause__ = cause
    cause.__cause__ = error

    def hook():
        raise error

    assert boundary.invoke(0, "on_run_start", hook).status == "failed"
    assert boundary.quarantined_slots == (0,)
    assert [row["failure_count"] for row in rows(tmp_path / "plugin_failures.jsonl")] == [1]


def test_implicit_cancellation_context_still_counts_as_failure(tmp_path):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)

    def hook():
        try:
            raise CancelledError("stopped")
        except CancelledError:
            raise RuntimeError("hook failed while handling cancellation")

    assert boundary.invoke(0, "on_run_start", hook).status == "failed"
    assert boundary.quarantined_slots == (0,)
    assert [row["failure_count"] for row in rows(tmp_path / "plugin_failures.jsonl")] == [1]


@pytest.mark.parametrize("before_launch", [True, False])
def test_codex_cancellation_propagates_without_state_or_log(tmp_path, before_launch):
    event = threading.Event()
    event.set()
    backend = CodexCLIBackend(cwd=str(tmp_path), codex_home=str(tmp_path / "auth"))
    with pytest.raises(RuntimeError, match="Codex local call cancelled") as cancelled:
        if before_launch:
            backend.generate_cancellable("prompt", cancel_event=event)
        else:
            _communicate_cancellable(object(), "prompt", timeout_sec=1, cancel_event=event)

    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)

    def hook():
        raise cancelled.value

    with pytest.raises(RuntimeError) as caught:
        boundary.invoke(0, "on_run_start", hook)
    assert caught.value is cancelled.value
    assert boundary.active_slots == (0,)
    assert boundary.quarantined_slots == ()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("error", [
    ProviderAdapterError(ProviderErrorKind.TIMEOUT, "cancelled"),
    RuntimeError("Codex local call cancelled"),
])
def test_ordinary_failures_count_even_with_cancellation_text(tmp_path, error):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)

    def hook():
        raise error

    assert boundary.invoke(0, "on_run_start", hook).status == "failed"
    assert boundary.quarantined_slots == (0,)
    assert rows(tmp_path / "plugin_failures.jsonl")[0]["failure_count"] == 1


@pytest.mark.parametrize("reason", [None, ProviderFailureReason.CANCELLED_INTERRUPT, ProviderFailureReason.CANCELLED_DEADLINE])
def test_provider_cancellation_propagates_without_state_or_log(tmp_path, reason):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)
    token = ProviderCancelToken()
    if reason is None:
        token.cancel()
    else:
        token.cancel(reason)
    original = None

    def hook():
        nonlocal original
        try:
            token.raise_if_cancelled()
        except ProviderCallCancelled as error:
            original = error
            raise

    with pytest.raises(ProviderCallCancelled) as caught:
        boundary.invoke(0, "on_run_start", hook)
    assert caught.value is original
    assert boundary.active_slots == (0,)
    assert boundary.quarantined_slots == ()
    assert not list(tmp_path.iterdir())


def test_ordinary_exception_group_counts_as_one_failure(tmp_path):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=2, run_dir=tmp_path)

    def hook():
        raise ExceptionGroup("hook", [ValueError(), ExceptionGroup("child", [RuntimeError()])])

    assert boundary.invoke(0, "on_run_start", hook).status == "failed"
    assert boundary.active_slots == (0,)
    assert [row["failure_count"] for row in rows(tmp_path / "plugin_failures.jsonl")] == [1]


def test_log_failure_propagates_and_failure_still_counts(tmp_path, monkeypatch):
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1, run_dir=tmp_path)

    def bad_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("libreevolve.core.plugin_failures.append_strict_jsonl", bad_write)
    marker = "sensitive hook error marker"
    with pytest.raises(OSError, match="disk full") as caught:
        boundary.invoke(0, "on_run_start", lambda: fail(marker))
    assert marker not in "".join(traceback.format_exception(caught.value))
    assert boundary.quarantined_slots == (0,)
    assert boundary.invoke(0, "on_run_start", fail).status == "skipped"


@pytest.mark.parametrize("threshold", [0, -1, True, 1.5, "2"])
def test_invalid_threshold_rejected(threshold):
    with pytest.raises(ValueError):
        PluginFailureBoundary([], policy="isolate", max_failures=threshold)


def test_invalid_policy_and_slot_refused_without_hook_or_file(tmp_path):
    with pytest.raises(ValueError):
        PluginFailureBoundary([], policy="other")
    boundary = PluginFailureBoundary([object()], policy="isolate", run_dir=tmp_path)
    for slot in (-1, 1, True, "0"):
        with pytest.raises((IndexError, TypeError)):
            boundary.invoke(slot, "on_run_start", lambda: pytest.fail("called"))
    assert not list(tmp_path.iterdir())


def test_concurrent_calls_cannot_pass_quarantine_threshold():
    boundary = PluginFailureBoundary([object()], policy="isolate", max_failures=1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: boundary.invoke(0, "on_run_start", fail).status, range(20)))
    assert outcomes.count("failed") == 1
    assert outcomes.count("skipped") == 19
