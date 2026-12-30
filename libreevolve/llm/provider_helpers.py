"""SDK-free mechanics shared by provider adapters; errors stay adapter-specific."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from random import Random

from libreevolve.core.redaction import redact_sensitive_text

_RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})


def resolve_env_api_key(
    explicit: object,
    environ: Mapping[str, str],
    *,
    provider: str,
    env_names: tuple[str, ...],
) -> tuple[str, str]:
    """Return the trimmed value and its source, checking env names in order."""
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise ValueError("api_key must be a non-empty string")
        return explicit.strip(), "api_key"
    if not env_names:
        raise ValueError("at least one API key environment name is required")
    for name in env_names:
        value = environ.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip(), name
    hint = f" ({env_names[0]} takes precedence)" if len(env_names) > 1 else ""
    raise ValueError(f"{provider} backend requires an API key: set {' or '.join(env_names)}{hint}")


def compute_backoff_delay(
    base: float, attempt: int, *, cap: float, rng: Random | None = None
) -> float:
    """Cap exponential backoff for a bounded, zero-based retry attempt.

    Supply a run-local RNG for full jitter. Without one, preserve the exact
    delays used by Gemini and Ollama without touching global random state.
    """
    if base <= 0:
        return 0.0
    ceiling = min(cap, base * (2**attempt))
    return ceiling if rng is None else rng.uniform(0.0, ceiling)


def redact_provider_secret(
    text: str,
    secrets: Iterable[str],
    *,
    redactor: Callable[[str], str] = redact_sensitive_text,
) -> str:
    """Remove known values, even short ones, before the adapter's pattern rules."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return redactor(text)


def classify_http_status_failure(status: object) -> tuple[int | None, bool]:
    """Return a valid HTTP status and whether that status permits a retry."""
    if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
        return None, False
    return status, status in _RETRYABLE_HTTP_STATUS
