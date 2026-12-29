"""Cancellation checks for callbacks whose ordinary failures can be isolated."""

import asyncio
from concurrent.futures import CancelledError

from libreevolve.llm.adapter_contract import ProviderAdapterError, ProviderErrorKind
from libreevolve.llm.anthropic import AnthropicCancelledError
from libreevolve.llm.codex_cli import CodexCancelledError
from libreevolve.llm.live_cancellation import ProviderCallCancelled
from libreevolve.llm.ollama import OllamaCallCancelledError

_CANCELLATIONS = (
    asyncio.CancelledError,
    CancelledError,
    CodexCancelledError,
    ProviderCallCancelled,
    AnthropicCancelledError,
    OllamaCallCancelledError,
)


def _is_cancellation(error: BaseException) -> bool:
    return isinstance(error, _CANCELLATIONS) or (
        isinstance(error, ProviderAdapterError) and error.kind is ProviderErrorKind.CANCELLED
    )


def contains_cancellation(error: Exception) -> bool:
    """Recognize cancellation through explicit causes and exception-group members."""
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)

        if _is_cancellation(current):
            return True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        cause = current.__cause__
        if cause is not None:
            pending.append(cause)
    return False
