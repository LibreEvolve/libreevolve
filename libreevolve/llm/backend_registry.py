"""Registry of LLM backend constructors: five built-in providers and custom.

Built-in provider classes are imported only when a backend is built, so
``import libreevolve`` never loads a provider SDK and the ``[providers]``
extra stays optional.

Custom backends (``type: custom``) name a class by ``"package.module:Class"``
import path.  Parsing a custom spec never imports anything: the import path
and keyword arguments are checked syntactically and for manifest safety.
Building one requires the exact import path to be in an explicit allowlist
passed by the caller; nothing is importable by default.  Local import of an
allowlisted module still runs that module's code: an allowlist is an opt-in,
not a sandbox.
"""

from __future__ import annotations

import importlib
import inspect
import keyword
import math
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.client_context import PROVIDER_CLIENT_CONTEXT_FIELDS
from libreevolve.llm.provider_retry import validate_provider_max_retries
from libreevolve.llm.request_params import provider_request_parameter_fields

BUILTIN_BACKEND_TYPES = ("anthropic", "codex", "gemini", "openai", "ollama")
CUSTOM_BACKEND_TYPE = "custom"
BACKEND_TYPES = (*BUILTIN_BACKEND_TYPES, CUSTOM_BACKEND_TYPE)
BACKEND_REGISTRY_SCHEMA = "libreevolve.backend_registry.v1"
CUSTOM_BACKEND_SPEC_FIELDS = frozenset({"import_path", "kwargs"})
MAX_CUSTOM_IMPORT_PATH_CHARS = 256
MAX_CUSTOM_KWARGS = 64
MAX_CUSTOM_KWARG_DEPTH = 4
MAX_CUSTOM_KWARG_STRING_CHARS = 4096
MAX_CUSTOM_KWARG_LIST_ITEMS = 256
_MAX_ERROR_DETAIL_CHARS = 300

_IDENTIFIER = r"[A-Za-z][A-Za-z0-9_]*"
_IMPORT_PATH_RE = re.compile(rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})*:{_IDENTIFIER}")
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_KEEP_ALIVE_RE = re.compile(r"-?\d+(?:\.\d+)?(?:ms|s|m|h)?")
_BACKEND_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,191}")
# Objects, credentials and prompt text are never accepted from config.
_RESERVED_CUSTOM_KWARGS = frozenset(
    {"client", "sleep", "environ", "rng", "headers", "prompt_roles", "model"}
)
_SECRET_KWARG_MARKERS = ("api_key", "apikey", "token", "secret", "password", "credential")

_CODEX_FIELDS = (
    "model",
    "max_tokens",
    "cwd",
    "sandbox",
    "timeout_sec",
    "reasoning_effort",
    "transcript_dir",
    "codex_home",
    "auth_name",
    "auth_homes",
    "auth_registry_path",
    "profile",
    "approval_policy",
    "ignore_user_config",
    "ignore_rules",
    "ephemeral",
    "output_json_field",
    "enable_features",
    "disable_features",
)
# Provider constructor arguments accepted from config.  Injected objects
# (client, sleep, environ, rng), raw keys (Gemini ``api_key``) and header
# values (Ollama ``headers``) are deliberately excluded: they cannot be
# recorded safely in a manifest.  ``prompt_roles`` is supplied separately.
_ANTHROPIC_FIELDS = (
    "model",
    "max_tokens",
    "temperature",
    "top_p",
    "stop",
    "timeout_sec",
    "provider_max_retries",
    "retry_base_delay_sec",
    "retry_max_delay_sec",
    "api_key_env",
)
_GEMINI_FIELDS = (
    "model",
    "max_tokens",
    "model_lane",
    "api_version",
    "timeout_sec",
    "temperature",
    "top_p",
    "stop",
    "seed",
    "provider_max_retries",
    "retry_backoff_sec",
)
_OPENAI_FIELDS = (
    "model",
    "max_tokens",
    "reasoning_effort",
    "api_mode",
    "temperature",
    "top_p",
    "stop",
    "seed",
    "timeout_sec",
    "base_url",
    "organization",
    "project",
    "api_key_env",
    "provider_max_retries",
    "retry_base_delay_sec",
    "retry_max_delay_sec",
)
_OLLAMA_FIELDS = (
    "model",
    "max_tokens",
    "host",
    "temperature",
    "top_p",
    "stop",
    "seed",
    "num_ctx",
    "keep_alive",
    "timeout_sec",
    "provider_max_retries",
    "retry_backoff_sec",
)

_BUILTIN_SPECS: dict[str, dict[str, object]] = {
    "anthropic": {
        "constructor": "libreevolve.llm.anthropic:AnthropicBackend",
        "constructor_fields": _ANTHROPIC_FIELDS,
        "optional_dependency": "providers",
        "credential_source": "environment",
    },
    "codex": {
        "constructor": "libreevolve.llm.codex_cli:CodexCLIBackend",
        "constructor_fields": _CODEX_FIELDS,
        "optional_dependency": None,
        "credential_source": "codex_oauth",
    },
    "gemini": {
        "constructor": "libreevolve.llm.gemini:GeminiBackend",
        "constructor_fields": _GEMINI_FIELDS,
        "optional_dependency": "providers",
        "credential_source": "environment",
    },
    "openai": {
        "constructor": "libreevolve.llm.openai:OpenAIBackend",
        "constructor_fields": _OPENAI_FIELDS,
        "optional_dependency": "providers",
        "credential_source": "environment",
    },
    "ollama": {
        "constructor": "libreevolve.llm.ollama:OllamaBackend",
        "constructor_fields": _OLLAMA_FIELDS,
        "optional_dependency": "providers",
        "credential_source": "none_local_server",
    },
}

# Parse-time checks for provider-specific constructor fields.  Common fields
# (model, max_tokens, timeout_sec), request parameters and client context are
# validated by the ensemble, request_params and client_context modules.
_PROVIDER_FIELD_KINDS: dict[str, dict[str, str]] = {
    "anthropic": {
        "provider_max_retries": "retries",
        "retry_base_delay_sec": "non_negative_number",
        "retry_max_delay_sec": "non_negative_number",
        "api_key_env": "env_name",  # pragma: allowlist secret
    },
    "gemini": {
        "model_lane": "label",
        "provider_max_retries": "retries",
        "retry_backoff_sec": "non_negative_number",
    },
    "openai": {
        "reasoning_effort": "label",
        "api_mode": "label",
        "api_key_env": "env_name",  # pragma: allowlist secret
        "provider_max_retries": "retries",
        "retry_base_delay_sec": "non_negative_number",
        "retry_max_delay_sec": "non_negative_number",
    },
    "ollama": {
        "num_ctx": "positive_int",
        "keep_alive": "keep_alive",
        "provider_max_retries": "retries",
        "retry_backoff_sec": "non_negative_number",
    },
}


class BackendRegistryError(ValueError):
    """Base class for backend registry configuration errors."""


class UnknownBackendTypeError(BackendRegistryError):
    """The spec names a backend type the registry does not know."""


class CustomBackendSpecError(BackendRegistryError):
    """A custom backend spec is malformed or unsafe to record."""


class CustomBackendNotAllowedError(CustomBackendSpecError):
    """The custom backend import path is not in the caller's allowlist."""


class CustomBackendImportError(BackendRegistryError, ImportError):
    """An allowlisted custom backend module or class could not be imported."""


class CustomBackendContractError(BackendRegistryError, TypeError):
    """The custom backend class or instance does not satisfy ``LLMBackend``."""


def builtin_backend_registry() -> dict[str, dict]:
    """Return metadata for backend types constructed by LibreEvolve."""
    registry: dict[str, dict] = {}
    for backend_type in BUILTIN_BACKEND_TYPES:
        spec = _BUILTIN_SPECS[backend_type]
        registry[backend_type] = {
            "type": backend_type,
            "constructor": spec["constructor"],
            "constructor_fields": list(spec["constructor_fields"]),
            "request_parameter_fields": sorted(provider_request_parameter_fields(backend_type)),
            "client_context_fields": sorted(PROVIDER_CLIENT_CONTEXT_FIELDS[backend_type]),
            "optional_dependency": spec["optional_dependency"],
            "credential_source": spec["credential_source"],
            "schema": BACKEND_REGISTRY_SCHEMA,
        }
    return registry


def backend_spec_fields(backend_type: str) -> frozenset[str]:
    """Return the constructor fields a built-in backend spec may set."""
    return frozenset(_constructor_fields(backend_type))


def validate_backend_registry_specs(specs: object) -> list[dict]:
    """Validate backend specs for registry-created provider constructors."""
    from libreevolve.llm.ensemble import validate_restored_backend_specs

    return validate_restored_backend_specs(specs)


def build_registry_backends(
    specs: object,
    *,
    prompt_roles: dict | None = None,
    custom_backend_allowlist: Iterable[str] | None = None,
) -> tuple[list, list[dict]]:
    """Build backend objects and metadata from validated registry specs.

    ``custom_backend_allowlist`` lists the exact ``module:Class`` import
    paths a ``type: custom`` spec may name; by default none are allowed.
    """
    normalized = validate_backend_registry_specs(specs)
    allowlist = validate_custom_backend_allowlist(custom_backend_allowlist)
    backends = []
    for spec in normalized:
        backend_type = spec["type"]
        if backend_type == CUSTOM_BACKEND_TYPE:
            backends.append(
                build_custom_backend_from_spec(
                    spec,
                    allowed_import_paths=allowlist,
                    prompt_roles=prompt_roles,
                )
            )
            continue
        cls = _backend_class(backend_type)
        fields = _constructor_fields(backend_type)
        kwargs = {key: deepcopy(value) for key, value in spec.items() if key in fields}
        if prompt_roles and _accepts_keyword(cls, "prompt_roles"):
            kwargs["prompt_roles"] = deepcopy(prompt_roles)
        backends.append(cls(**kwargs))
    metadata = [_backend_metadata_from_spec(spec) for spec in normalized]
    return backends, metadata


def normalize_provider_backend_fields(
    backend_type: str,
    spec: Mapping[str, object],
    *,
    label: str,
) -> dict[str, object]:
    """Validate provider-specific constructor fields without importing a provider.

    Returns the normalized fields.  OpenAI cross-field rules (reasoning
    effort per model family, api_mode, and stop/seed under the Responses API)
    come from the SDK-free ``openai_compat`` module so they fail at parse time.
    """
    kinds = _PROVIDER_FIELD_KINDS.get(backend_type, {})
    item: dict[str, object] = {}
    for name, kind in kinds.items():
        if name in spec:
            item[name] = _validate_field_kind(spec[name], kind=kind, field=f"{label}.{name}")
    if backend_type == "openai":
        _validate_openai_cross_fields(spec, item, label=label)
    if backend_type == "anthropic":
        base = item.get("retry_base_delay_sec")
        cap = item.get("retry_max_delay_sec")
        if base is not None and cap is not None and cap < base:
            raise ValueError(f"{label}.retry_max_delay_sec must be >= retry_base_delay_sec")
    return item


# -- custom backends ------------------------------------------------------


def validate_custom_backend_import_path(value: object, *, field: str = "import_path") -> str:
    """Check a ``package.module:Class`` path syntactically; never imports it."""
    if not isinstance(value, str) or not value:
        raise CustomBackendSpecError(f"{field} must be a 'package.module:Class' string")
    if len(value) > MAX_CUSTOM_IMPORT_PATH_CHARS:
        raise CustomBackendSpecError(
            f"{field} must be at most {MAX_CUSTOM_IMPORT_PATH_CHARS} characters"
        )
    if _IMPORT_PATH_RE.fullmatch(value) is None:
        raise CustomBackendSpecError(
            f"{field} must be a 'package.module:Class' path of public identifiers"
        )
    if any(keyword.iskeyword(part) for part in re.split(r"[.:]", value)):
        raise CustomBackendSpecError(f"{field} must not contain Python keywords")
    return value


def validate_custom_backend_allowlist(value: Iterable[str] | None) -> frozenset[str]:
    """Validate an allowlist of exact custom backend import paths."""
    if value is None:
        return frozenset()
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise CustomBackendSpecError("custom_backend_allowlist must be a list of import paths")
    return frozenset(
        validate_custom_backend_import_path(item, field="custom_backend_allowlist entry")
        for item in value
    )


def validate_custom_backend_spec(
    spec: Mapping[str, object],
    *,
    label: str = "backend",
) -> dict[str, object]:
    """Validate the ``import_path`` and ``kwargs`` of a custom backend spec.

    Pure and side-effect free: nothing is imported.  ``kwargs`` must be
    JSON-safe, carry no secret-looking values or credential-named keys, and
    must not name injected objects reserved by the registry.
    """
    if spec.get("type") != CUSTOM_BACKEND_TYPE:
        raise CustomBackendSpecError(f"{label}.type must be {CUSTOM_BACKEND_TYPE!r}")
    if "import_path" not in spec:
        raise CustomBackendSpecError(f"{label}.import_path is required for custom backends")
    import_path = validate_custom_backend_import_path(
        spec["import_path"], field=f"{label}.import_path"
    )
    kwargs = _validate_custom_kwargs(spec.get("kwargs", {}), field=f"{label}.kwargs")
    return {"import_path": import_path, "kwargs": kwargs}


def build_custom_backend_from_spec(
    spec: Mapping[str, object],
    *,
    allowed_import_paths: Iterable[str] | None,
    prompt_roles: dict | None = None,
    label: str = "backend",
):
    """Import and construct an allowlisted custom backend.

    The spec is re-validated and checked against ``allowed_import_paths``
    before anything is imported.  The class must accept the given keyword
    arguments, and the instance must expose ``generate()`` and a
    manifest-safe ``name``.
    """
    validated = validate_custom_backend_spec(spec, label=label)
    import_path = validated["import_path"]
    allowlist = validate_custom_backend_allowlist(allowed_import_paths)
    if import_path not in allowlist:
        raise CustomBackendNotAllowedError(
            f"{label}.import_path {import_path!r} is not in the custom backend allowlist; "
            "custom backends must be explicitly allowed by the caller"
        )
    kwargs = dict(validated["kwargs"])
    if "model" in spec:
        kwargs["model"] = spec["model"]
    cls = _import_custom_class(import_path, label=label)
    if prompt_roles and _accepts_keyword(cls, "prompt_roles"):
        kwargs["prompt_roles"] = deepcopy(prompt_roles)
    try:
        inspect.signature(cls).bind(**kwargs)
    except TypeError as exc:
        raise CustomBackendSpecError(
            f"{label}.kwargs do not match {import_path} constructor: {_safe_detail(exc)}"
        ) from None
    except ValueError:
        pass  # no introspectable signature; let the constructor decide
    backend = cls(**kwargs)
    _check_backend_contract(backend, import_path=import_path, label=label)
    return backend


# -- internals ------------------------------------------------------------


def _constructor_fields(backend_type: str) -> tuple[str, ...]:
    spec = _BUILTIN_SPECS.get(backend_type)
    if spec is None:
        raise UnknownBackendTypeError(
            f"Unknown backend type {backend_type!r}. Valid: {list(BACKEND_TYPES)}"
        )
    return spec["constructor_fields"]  # type: ignore[return-value]


def _backend_class(backend_type: str):
    spec = _BUILTIN_SPECS.get(backend_type)
    if spec is None:
        raise UnknownBackendTypeError(
            f"Unknown backend type {backend_type!r}. Valid: {list(BACKEND_TYPES)}"
        )
    module_name, _, class_name = str(spec["constructor"]).partition(":")
    return getattr(importlib.import_module(module_name), class_name)


def _accepts_keyword(cls: object, name: str) -> bool:
    try:
        parameters = inspect.signature(cls).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return parameters[name].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _import_custom_class(import_path: str, *, label: str):
    module_name, _, class_name = import_path.partition(":")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - surfaced as a typed import error
        raise CustomBackendImportError(
            f"{label}.import_path module {module_name!r} could not be imported "
            f"({type(exc).__name__}): {_safe_detail(exc)}"
        ) from None
    try:
        cls = getattr(module, class_name)
    except AttributeError:
        raise CustomBackendImportError(
            f"{label}.import_path {import_path!r}: module has no attribute {class_name!r}"
        ) from None
    if not inspect.isclass(cls):
        raise CustomBackendContractError(f"{label}.import_path {import_path!r} must name a class")
    return cls


def _check_backend_contract(backend: object, *, import_path: str, label: str) -> None:
    if not callable(getattr(backend, "generate", None)):
        raise CustomBackendContractError(
            f"{label}: {import_path} instance must define a callable generate(prompt, **kwargs)"
        )
    try:
        name = backend.name  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - surfaced as a contract error
        raise CustomBackendContractError(
            f"{label}: {import_path} instance name raised {type(exc).__name__}"
        ) from None
    if (
        not isinstance(name, str)
        or _BACKEND_NAME_RE.fullmatch(name) is None
        or redact_sensitive_text(name) != name
    ):
        raise CustomBackendContractError(
            f"{label}: {import_path} instance must have a manifest-safe string name"
        )


def _validate_custom_kwargs(value: object, *, field: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise CustomBackendSpecError(f"{field} must be a mapping")
    if len(value) > MAX_CUSTOM_KWARGS:
        raise CustomBackendSpecError(f"{field} accepts at most {MAX_CUSTOM_KWARGS} arguments")
    normalized: dict[str, object] = {}
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key.isidentifier()
            or keyword.iskeyword(key)
            or key.startswith("_")
        ):
            raise CustomBackendSpecError(f"{field} keys must be public Python identifiers")
        if key in _RESERVED_CUSTOM_KWARGS:
            raise CustomBackendSpecError(
                f"{field}.{key} is reserved and cannot be set from config"
            )
        lowered = key.lower()
        if any(marker in lowered for marker in _SECRET_KWARG_MARKERS) and not lowered.endswith(
            "_env"
        ):
            raise CustomBackendSpecError(
                f"{field}.{key} looks like a credential; pass an environment variable "
                "name (e.g. api_key_env) instead"
            )
        normalized[key] = _validate_json_safe(item, field=f"{field}.{key}", depth=1)
    return normalized


def _validate_json_safe(value: object, *, field: str, depth: int) -> object:
    if depth > MAX_CUSTOM_KWARG_DEPTH:
        raise CustomBackendSpecError(f"{field} nests deeper than {MAX_CUSTOM_KWARG_DEPTH} levels")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CustomBackendSpecError(f"{field} must be a finite number")
        return value
    if isinstance(value, str):
        if len(value) > MAX_CUSTOM_KWARG_STRING_CHARS:
            raise CustomBackendSpecError(
                f"{field} must be at most {MAX_CUSTOM_KWARG_STRING_CHARS} characters"
            )
        if redact_sensitive_text(value) != value:
            raise CustomBackendSpecError(f"{field} must not contain secret-looking text")
        return value
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_CUSTOM_KWARG_LIST_ITEMS:
            raise CustomBackendSpecError(
                f"{field} accepts at most {MAX_CUSTOM_KWARG_LIST_ITEMS} items"
            )
        return [
            _validate_json_safe(item, field=f"{field}[{index}]", depth=depth + 1)
            for index, item in enumerate(value)
        ]
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CustomBackendSpecError(f"{field} keys must be strings")
            result[key] = _validate_json_safe(item, field=f"{field}.{key}", depth=depth + 1)
        return result
    raise CustomBackendSpecError(f"{field} must be JSON-safe (got {type(value).__name__})")


def _validate_field_kind(value: object, *, kind: str, field: str) -> object:
    if kind == "retries":
        return validate_provider_max_retries(value, field=field)
    if kind == "non_negative_number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} must be a finite number >= 0")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{field} must be a finite number >= 0")
        return number
    if kind == "positive_int":
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{field} must be a positive integer")
        return value
    if kind == "env_name":
        if not isinstance(value, str) or _ENV_NAME_RE.fullmatch(value) is None:
            raise ValueError(f"{field} must be an upper-case environment variable name")
        return value
    if kind == "label":
        if (
            not isinstance(value, str)
            or _LABEL_RE.fullmatch(value) is None
            or redact_sensitive_text(value) != value
        ):
            raise ValueError(f"{field} must be a manifest-safe label")
        return value
    if kind == "keep_alive":
        if isinstance(value, str):
            if _KEEP_ALIVE_RE.fullmatch(value) is None:
                raise ValueError(f"{field} must be seconds or a duration like '5m'")
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} must be seconds or a duration like '5m'")
        if not math.isfinite(float(value)):
            raise ValueError(f"{field} must be a finite number")
        return float(value)
    raise AssertionError(f"unknown field kind {kind!r}")


def _validate_openai_cross_fields(
    spec: Mapping[str, object],
    item: dict[str, object],
    *,
    label: str,
) -> None:
    from libreevolve.llm.openai_compat import (
        resolve_openai_api_mode,
        validate_openai_reasoning_effort,
        validate_openai_sampling_parameters,
    )

    effort = validate_openai_reasoning_effort(
        item.get("reasoning_effort"),
        model=spec.get("model"),
        field=f"{label}.reasoning_effort",
    )
    resolved = resolve_openai_api_mode(
        item.get("api_mode"),
        reasoning_effort=effort,
        field=f"{label}.api_mode",
    )
    validate_openai_sampling_parameters(
        api_mode=resolved,
        temperature=spec.get("temperature"),
        top_p=spec.get("top_p"),
        stop=spec.get("stop"),
        seed=spec.get("seed"),
    )


def _safe_detail(exc: BaseException) -> str:
    return redact_sensitive_text(str(exc))[:_MAX_ERROR_DETAIL_CHARS]


def _backend_metadata_from_spec(spec: dict) -> dict:
    metadata = {
        "cost": spec.get("cost", 1.0),
        "latency": spec.get("latency", 1.0),
        "depth": spec.get("depth", 1.0),
        "role": spec.get("role", "general"),
    }
    if "cost_usd_per_million_tokens" in spec:
        metadata["cost_usd_per_million_tokens"] = spec[
            "cost_usd_per_million_tokens"
        ]
    if "prompt_max_estimated_tokens" in spec:
        metadata["prompt_max_estimated_tokens"] = spec[
            "prompt_max_estimated_tokens"
        ]
    if "context_window_tokens" in spec:
        metadata["context_window_tokens"] = spec["context_window_tokens"]
        metadata["reserved_output_tokens"] = spec.get(
            "reserved_output_tokens",
            spec.get("max_tokens", 0),
        )
    return metadata
