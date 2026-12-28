"""Cancellation checks for callbacks whose ordinary failures can be isolated."""

from concurrent.futures import CancelledError

from libreevolve.llm.adapter_contract import ProviderAdapterError, ProviderErrorKind
from libreevolve.llm.anthropic import AnthropicCancelledError
from libreevolve.llm.codex_cli import CodexCancelledError
from libreevolve.llm.live_cancellation import ProviderCallCancelled
from libreevolve.llm.ollama import OllamaCallCancelledError

_CANCELLATIONS = (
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
    """Recognize cancellation even inside a mixed or nested exception group."""
    if isinstance(error, ExceptionGroup):
        return error.subgroup(_is_cancellation) is not None
    return _is_cancellation(error)
