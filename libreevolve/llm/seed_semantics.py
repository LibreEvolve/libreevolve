"""Sampling seeds and an opt-in, serial probe for the built-in adapters.

A request seed is separate from run-local selection and retry jitter. Even
when forwarded, it cannot guarantee replay across calls, models or servers.
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from libreevolve.llm.base import LLMBackend
from libreevolve.llm.ensemble import validate_llm_prompt
from libreevolve.llm.provider_metadata import safe_provider_response_metadata
from libreevolve.llm.request_params import validate_request_parameters_telemetry


@dataclass(frozen=True)
class SeedSemantics:
    """SDK request path and optional field in bounded provider diagnostics."""

    request_path: Literal["seed", "config.seed", "options.seed"] | None
    capture_field: Literal["system_fingerprint", "model_version"] | None = None

    @property
    def support(self) -> Literal["best_effort", "unsupported"]:
        return "unsupported" if self.request_path is None else "best_effort"


# Keys use resolved adapter modes, not the OpenAI policy (auto/chat aliases).
# Anthropic's constructor seed controls local retry jitter only. Codex exec
# exposes neither a sampling seed flag nor an API mode.
SEED_SEMANTICS: Mapping[tuple[str, str | None], SeedSemantics] = MappingProxyType({
    ("openai", "chat_completions"): SeedSemantics("seed", "system_fingerprint"),
    ("openai", "responses"): SeedSemantics(None),
    ("anthropic", "messages"): SeedSemantics(None),
    ("gemini", "generate_content"): SeedSemantics("config.seed", "model_version"),
    ("ollama", "chat"): SeedSemantics("options.seed"),
    ("codex", None): SeedSemantics(None),
})


@dataclass(frozen=True)
class ReproducibilityProbe:
    provider: str
    api_mode: str | None
    requested_seed: int | None
    request_seed: int | None
    n_repeats: int
    exact_match_rate: float
    capture_field: str | None
    capture_sha256: tuple[str | None, ...]

    @property
    def drift(self) -> bool | None:
        """False only with complete, identical observations; None if unknown."""
        observed = set(self.capture_sha256)
        if len(observed - {None}) > 1:
            return True
        return None if None in observed else False


def _capture_digest(backend: LLMBackend, field: str | None) -> str | None:
    if field is None:
        return None
    metadata = safe_provider_response_metadata(getattr(backend, "provider_response_metadata", None))
    diagnostics = metadata.get("provider_diagnostics") or {}
    for item in diagnostics.get("items", ()):
        if item["key"] == field and item["value_type"] == "str" and item["chars"]:
            # Compare the original digest, not a possibly truncated display label.
            return item["sha256"]
    return None


def probe_repeated_call_reproducibility(
    backend: LLMBackend,
    prompt: str,
    n_repeats: int = 3,
    seed: int | None = None,
) -> ReproducibilityProbe:
    """Compare each subsequent returned string exactly with the first.

    Only use a dedicated, mocked or explicitly authorized backend: this invokes
    generate directly, outside ensemble budgets, and adapter retries may apply.
    Built-ins bind sampling parameters at construction, not via generate kwargs.
    On a supported route, seed asserts that configuration before any call;
    omit it to measure the current configuration. Unsupported routes warn and
    run unseeded if a seed was requested. Backend errors propagate immediately.
    """
    if type(n_repeats) is not int or n_repeats < 2:
        raise ValueError("n_repeats must be an integer of at least 2")
    prompt = validate_llm_prompt(prompt)
    if seed is not None:
        validate_request_parameters_telemetry({"seed": seed}, "probe")

    provider = backend.name.partition("/")[0]
    if provider == "codex-cli":
        provider = "codex"
    mode = getattr(backend, "api_mode", None)
    semantics = SEED_SEMANTICS.get((provider, mode))
    if semantics is None:
        raise ValueError("unknown backend or API mode for seed probe")

    request_seed = None
    if semantics.support == "unsupported":
        if seed is not None:
            warnings.warn(
                f"{provider}/{mode or 'exec'}: sampling seed unsupported; probing unseeded",
                stacklevel=2,
            )
    else:
        attribute = "sampling_parameters" if provider == "openai" else "request_parameters"
        parameters = getattr(backend, attribute)
        if "seed" in parameters:
            request_seed = validate_request_parameters_telemetry(
                {"seed": parameters["seed"]}, attribute
            )["seed"]
        if seed is not None and request_seed != seed:
            raise ValueError("configure the backend with the requested seed before probing")

    first = backend.generate(prompt)
    captures = [_capture_digest(backend, semantics.capture_field)]
    matches = 0
    for _ in range(n_repeats - 1):
        matches += backend.generate(prompt) == first
        captures.append(_capture_digest(backend, semantics.capture_field))
    return ReproducibilityProbe(
        provider=provider,
        api_mode=mode,
        requested_seed=seed,
        request_seed=request_seed,
        n_repeats=n_repeats,
        exact_match_rate=matches / (n_repeats - 1),
        capture_field=semantics.capture_field,
        capture_sha256=tuple(captures),
    )
