"""Compare validated profile settings without exposing arbitrary configuration values."""

from dataclasses import asdict, fields
from pathlib import Path

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.config_profiles import load_config_profile

CATEGORIES = ("budgets", "backends", "evolution", "evaluator", "prompt_and_context", "plugins")
# Only these scalar fields are suitable for display. Everything else, including
# arbitrary backend, prompt, path and future plugin values, remains opaque.
_PUBLIC_NUMBERS = {
    "seed", "max_generations", "max_evaluations", "max_runtime_seconds",
    "max_evaluator_seconds", "max_evaluator_subprocess_attempts",
    "max_evaluator_stage_samples", "max_evaluator_retry_attempts",
    "max_evaluator_timeouts", "max_evaluator_sample_budget_exhaustions",
    "max_evaluator_stage_budget_exhaustions", "max_llm_calls",
    "max_llm_provider_attempts", "max_llm_tokens", "max_llm_cost_microusd",
    "max_llm_seconds", "eval_timeout_sec",
}
_BACKEND_KEYS = frozenset({
    "type", "model", "max_tokens", "reasoning_effort", "timeout_sec", "cost",
    "latency", "depth", "role", "api_key_env", "host", "base_url",
    "temperature", "top_p", "context_window_tokens", "reserved_output_tokens",
    "prompt_max_estimated_tokens", "cost_usd_per_million_tokens",
})
_MISSING = object()


def _category(name: str) -> str:
    if name.startswith("plugin"):
        return "plugins"
    if (name in _PUBLIC_NUMBERS - {"seed", "eval_timeout_sec"}
            or name == "compute_budget" or name.startswith("llm_role_") and name.endswith("limits")):
        return "budgets"
    if name == "backends" or name.startswith(("llm_", "ensemble_", "provider_")):
        return "backends"
    if name.startswith(("eval_", "evaluator_", "validator_", "candidate_language_", "candidate_build_")) or name == "external_command_policy":
        return "evaluator"
    if name.startswith(("prompt_", "meta_prompt_", "semantic_delta_", "explicit_context_")):
        return "prompt_and_context"
    return "evolution"


def _load(path: str | Path) -> dict:
    profile = load_config_profile(path)
    names = {item.name for item in fields(Config)}
    if set(profile.values) - names:
        raise ConfigError("Config profile contains unknown fields")
    try:
        # The generated run ID is an identity, not a profile default.
        config = Config(**({"run_id": "profile-comparison"} | profile.values))
    except (ConfigError, TypeError, ValueError):
        raise ConfigError("Config profile contains invalid settings") from None
    return asdict(config)


def _display(value: object, root: str, path: str) -> object:
    if value is _MISSING:
        return {"present": False}
    if path == root and root in _PUBLIC_NUMBERS and (value is None or type(value) in (int, float)):
        return value
    return "<redacted>"


def _walk(left: object, right: object, root: str, path: str, changes: list) -> None:
    if left == right and type(left) is type(right):
        return
    if isinstance(left, dict) and isinstance(right, dict):
        # Arbitrary mapping keys may themselves contain private data. Only
        # descend through known backend fields; all other mappings are opaque.
        keys = set(left) | set(right)
        if root == "backends" and keys <= _BACKEND_KEYS:
            for key in sorted(keys):
                _walk(left.get(key, _MISSING), right.get(key, _MISSING), root, f"{path}.{key}", changes)
            return
    if isinstance(left, list) and isinstance(right, list) and root == "backends" and len(left) == len(right):
        for index, (a, b) in enumerate(zip(left, right)):
            _walk(a, b, root, f"{path}[{index}]", changes)
        return
    changes.append({"path": path, "left": _display(left, root, path), "right": _display(right, root, path)})


def diff_config_profiles(left: str | Path, right: str | Path) -> dict:
    """Return deterministic categorized changes and fairness-relevant fields.

    Profiles are validated offline; no environment values or providers are read.
    Redacted values can differ even when both display identically.
    """
    a, b = _load(left), _load(right)
    changes = {category: [] for category in CATEGORIES}
    fairness = []
    for name in sorted(a):
        if a[name] == b[name] and type(a[name]) is type(b[name]):
            continue
        category = _category(name)
        _walk(a[name], b[name], name, name, changes[category])
        if name in {"seed", "eval_stages", "eval_timeout_sec", "llm_call_timeout_sec"} or category == "budgets":
            fairness.append(name)
    return {"changes": changes, "fairness": fairness}
