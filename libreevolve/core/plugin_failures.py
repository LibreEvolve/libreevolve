"""Internal, run-local boundary for optional plugin hook calls.

Slots are positions in the plugin sequence supplied at construction, including
when several slots contain instances of the same class. Calls on this boundary
are serialized so a quarantined slot cannot start another call concurrently.
This helper does not wire itself into the run lifecycle or configuration.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Generic, Literal, TypeVar

from libreevolve.core.jsonl import append_strict_jsonl
from libreevolve.llm.adapter_contract import ProviderAdapterError, ProviderErrorKind
from libreevolve.llm.anthropic import AnthropicCancelledError
from libreevolve.llm.codex_cli import CodexCancelledError
from libreevolve.llm.live_cancellation import ProviderCallCancelled
from libreevolve.llm.ollama import OllamaCallCancelledError

T = TypeVar("T")
Status = Literal["success", "failed", "skipped"]
_CANCELLATIONS = (
    CancelledError,
    CodexCancelledError,
    ProviderCallCancelled,
    AnthropicCancelledError,
    OllamaCallCancelledError,
)
_HOOKS = frozenset({
    "on_run_start", "on_generation_start", "on_prompt_build",
    "build_extra_context", "on_candidate_evaluated", "on_evaluated",
    "on_generation_end", "on_run_end", "prompt_context",
    "prompt_context_metadata", "run_artifacts_metadata",
})


def _is_cancellation(error: BaseException) -> bool:
    return isinstance(error, _CANCELLATIONS) or (
        isinstance(error, ProviderAdapterError) and error.kind is ProviderErrorKind.CANCELLED
    )


@dataclass(frozen=True)
class HookOutcome(Generic[T]):
    """Distinguish a successful None result from failure and quarantine."""

    status: Status
    value: T | None = None


class PluginFailureBoundary:
    """Track hook failures for one run; optionally append failure diagnostics.

    Cancellation and other interruptions propagate. Diagnostic records deliberately omit
    exception text, which can contain arbitrary secrets or unbounded content.
    A logging error propagates; the already observed hook failure still counts.
    The caller is responsible for creating a new boundary for every run.
    """

    def __init__(
        self,
        plugins: Sequence[object],
        *,
        policy: Literal["fail_closed", "isolate"] = "fail_closed",
        max_failures: int = 3,
        run_dir: Path | None = None,
    ) -> None:
        if policy not in ("fail_closed", "isolate"):
            raise ValueError("unknown plugin failure policy")
        if type(max_failures) is not int or max_failures < 1:
            raise ValueError("max_failures must be a positive integer")
        self._policy = policy
        self._max_failures = max_failures
        self._counts = [0] * len(plugins)
        self._run_dir = Path(run_dir) if run_dir is not None else None
        self._lock = RLock()

    @property
    def active_slots(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(i for i, count in enumerate(self._counts) if count < self._max_failures)

    @property
    def quarantined_slots(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(i for i, count in enumerate(self._counts) if count >= self._max_failures)

    def invoke(self, slot: int, hook: str, call: Callable[[], T]) -> HookOutcome[T]:
        """Invoke one named hook, returning an explicit outcome in isolate mode."""
        with self._lock:
            if type(slot) is not int:
                raise TypeError("slot must be an integer")
            if slot < 0 or slot >= len(self._counts):
                raise IndexError("unknown plugin slot")
            if hook not in _HOOKS:
                raise ValueError("unknown plugin hook")
            if self._counts[slot] >= self._max_failures:
                return HookOutcome("skipped")
            try:
                value = call()
            except Exception as error:
                if self._policy == "fail_closed" or _is_cancellation(error):
                    raise
                if isinstance(error, ExceptionGroup) and error.subgroup(_is_cancellation) is not None:
                    raise
                self._counts[slot] += 1
            else:
                return HookOutcome("success", value)
            if self._run_dir is not None:
                append_strict_jsonl(self._run_dir / "plugin_failures.jsonl", {
                    "slot": slot,
                    "hook": hook,
                    "failure_count": self._counts[slot],
                    "quarantined": self._counts[slot] >= self._max_failures,
                    "error": "[REDACTED]",
                })
            return HookOutcome("failed")
