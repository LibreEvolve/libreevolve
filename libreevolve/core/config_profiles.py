"""Standalone config profiles, env-var API key references and CLI overrides (#308).

A *config profile* is a YAML file with the same top-level keys as a problem's
``config.yaml``.  ``libreevolve run --config PROFILE`` layers it over the
problem's own ``config.yaml``; ``--backend TYPE[:MODEL]`` replaces the backend
list with a single backend; explicit CLI limit flags win over both.  Layering
is by top-level key: a key set in a later layer replaces the earlier value
whole (``backends`` lists are never spliced element by element), so the
effective config is predictable from the files alone.

Credentials never live in config.  A profile or ``config.yaml`` may name the
*environment variable* that holds a provider key (``api_key_env:
OPENAI_API_KEY``); the Codex lane authenticates through the Codex CLI's own
OAuth login (``auth_name`` / ``auth_registry_path``), which is the supported
credential helper.  Any mapping key that names a literal credential
(``api_key``, ``token``, ``password``, ``authorization`` ...) and any string
value that looks like a secret is rejected, and every error message names a
field path only, never the offending value, so a rejected profile can be
logged safely.

The provenance record :func:`config_profile_source_record` returns carries the
profile's file name, SHA-256 and size; :func:`credential_env_references`
reports which environment variables are referenced and whether each is set,
never their values.  Nothing here reads a secret value, makes a network call
or changes the default and ``alpha init`` configs.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

from libreevolve.core.config import ConfigError
from libreevolve.core.redaction import redact_sensitive_text

CONFIG_PROFILE_SOURCE_SCHEMA = "libreevolve.config_profile_source.v1"
CREDENTIAL_ENV_REFERENCES_SCHEMA = "libreevolve.credential_env_references.v1"
MAX_CONFIG_PROFILE_BYTES = 1_000_000
_MAX_SCAN_DEPTH = 32

# Mapping keys that always denote a literal credential, compared after
# lower-casing and mapping ``-`` to ``_``.  ``token`` is matched exactly so
# budget fields such as ``max_tokens`` stay legal.
LITERAL_CREDENTIAL_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth_token",
        "authorization",
        "bearer",
        "bearer_token",
        "client_secret",
        "credential",
        "credentials",
        "id_token",
        "passwd",
        "password",
        "private_key",
        "proxy_authorization",
        "refresh_token",
        "secret",
        "secret_key",
        "session_token",
        "token",
        "x_api_key",
    }
)
# Substrings that mark a key as credential-bearing even when the exact name is
# new (``openai_api_key``, ``db_password``, ...).
LITERAL_CREDENTIAL_KEY_MARKERS = (
    "api_key",
    "apikey",
    "authorization",
    "client_secret",
    "password",
    "private_key",
    "secret_key",
)
# A key ending in one of these names an environment variable, not a value.
ENV_REFERENCE_SUFFIXES = ("_env",)
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_SHORTHAND_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
# The validated engineering-preview lane; ``--backend codex`` selects it.
_CODEX_PREVIEW_BACKEND = {"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"}
_API_KEY_ENV_BACKEND_TYPES = frozenset({"openai", "anthropic", "gemini"})


class ConfigProfileError(ConfigError):
    """Raised when a config profile, backend shorthand or override is invalid."""


@dataclass(frozen=True)
class ConfigProfile:
    """A parsed profile mapping plus the manifest-safe record of where it came from."""

    values: dict[str, Any] = field(repr=False)
    source: dict[str, Any]

    def __repr__(self) -> str:  # keys only: values never reach logs or traces
        return f"ConfigProfile(keys={sorted(self.values)!r}, source={self.source!r})"


def _normalized_key(key: str) -> str:
    return key.lower().replace("-", "_")


def is_literal_credential_key(key: object) -> bool:
    """Return whether ``key`` names a literal credential rather than an env var."""

    if not isinstance(key, str):
        return False
    normalized = _normalized_key(key)
    if normalized.endswith(ENV_REFERENCE_SUFFIXES):
        return False
    if normalized in LITERAL_CREDENTIAL_KEYS:
        return True
    return any(marker in normalized for marker in LITERAL_CREDENTIAL_KEY_MARKERS)


def find_literal_credentials(value: object, *, path: str = "") -> list[str]:
    """Return the field paths in ``value`` that hold or name a literal credential.

    A path is reported when its key is a credential key (see
    :func:`is_literal_credential_key`) or its string value looks like a secret
    to :func:`libreevolve.core.redaction.redact_sensitive_text`.  Paths only:
    the values are never returned.
    """

    found: list[str] = []
    _scan(value, path, found, depth=0)
    return found


def _scan(value: object, path: str, found: list[str], *, depth: int) -> None:
    if depth > _MAX_SCAN_DEPTH:
        raise ConfigProfileError(f"{path or 'config'} nests deeper than {_MAX_SCAN_DEPTH} levels")
    if isinstance(value, Mapping):
        for key, item in value.items():
            label = _child_label(path, key)
            if is_literal_credential_key(key) or (
                isinstance(key, str) and redact_sensitive_text(key) != key
            ):
                found.append(label)
                continue
            _scan(item, label, found, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan(item, f"{path}[{index}]", found, depth=depth + 1)
    elif isinstance(value, str) and redact_sensitive_text(value) != value:
        found.append(path or "config")


def _child_label(path: str, key: object) -> str:
    if isinstance(key, str) and _ENV_NAME_RE.fullmatch(key.upper()) and redact_sensitive_text(key) == key:
        name = key
    else:
        name = "<key>"
    return f"{path}.{name}" if path else name


def reject_literal_credentials(values: object, *, source: str = "config.yaml") -> None:
    """Raise :class:`ConfigProfileError` if ``values`` contains a literal credential."""

    paths = find_literal_credentials(values)
    if paths:
        raise ConfigProfileError(
            f"{source} must not contain literal credentials (found at {', '.join(paths)}); "
            "set api_key_env to the name of an environment variable that holds the key, "
            "or use the Codex CLI's own OAuth login for the codex backend"
        )


def literal_credential_field_hint(keys: list[str]) -> str:
    """Return a hint for ``Config`` errors when unsupported ``keys`` are credentials."""

    if any(is_literal_credential_key(key) for key in keys):
        return (
            "; literal API keys are not accepted in config, set api_key_env to an "
            "environment variable name instead"
        )
    return ""


def _is_safe_env_reference_name(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and _ENV_NAME_RE.fullmatch(value) is not None
        and redact_sensitive_text(value) == value
    )


def validate_env_reference_name(label: str, value: object) -> str:
    """Validate an ``*_env`` reference: an upper-case env var name, not a value."""

    if not _is_safe_env_reference_name(value):
        raise ConfigProfileError(
            f"{label} must be an upper-case environment variable name such as "
            "'OPENAI_API_KEY', not a key value"
        )
    return value


def validate_env_references(values: object, *, path: str = "") -> None:
    """Check every ``*_env`` key in ``values`` names a valid environment variable."""

    if isinstance(values, Mapping):
        for key, item in values.items():
            label = _child_label(path, key)
            if isinstance(key, str) and _normalized_key(key).endswith(ENV_REFERENCE_SUFFIXES):
                if not isinstance(item, (Mapping, list, tuple)):
                    validate_env_reference_name(label, item)
                    continue
            validate_env_references(item, path=label)
    elif isinstance(values, (list, tuple)):
        for index, item in enumerate(values):
            validate_env_references(item, path=f"{path}[{index}]")


def validate_profile_mapping(values: object, *, source: str = "config profile") -> dict[str, Any]:
    """Validate a raw profile mapping: string keys, no credentials, valid env refs."""

    if values is None:
        values = {}
    if not isinstance(values, Mapping):
        raise ConfigProfileError(f"{source} must contain a YAML mapping at the top level")
    non_string = [key for key in values if not isinstance(key, str)]
    if non_string:
        raise ConfigProfileError(f"{source} top-level config keys must be strings")
    reject_literal_credentials(values, source=source)
    validate_env_references(values)
    return dict(values)


def config_profile_source_record(path: Path, raw_bytes: bytes) -> dict[str, Any]:
    """Return the manifest-safe provenance record of a profile file."""

    return {
        "schema": CONFIG_PROFILE_SOURCE_SCHEMA,
        "path": path.name,
        "status": "ok",
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "bytes": len(raw_bytes),
    }


def load_config_profile(path: str | os.PathLike[str]) -> ConfigProfile:
    """Read and validate the YAML profile at ``path``.

    Links, non-regular files, files over :data:`MAX_CONFIG_PROFILE_BYTES`,
    non-UTF-8 text, duplicate keys, YAML anchors and aliases are refused.
    Error messages name the file by its base name only.
    """

    from libreevolve.core.yaml_utils import redacted_yaml_error, safe_load_unique
    import yaml

    profile_path = Path(path)
    label = profile_path.name or "config profile"
    if _is_link(profile_path):
        raise ConfigProfileError(f"config profile {label} must not be a link")
    if not profile_path.exists():
        raise ConfigProfileError(f"config profile {label} does not exist")
    if not profile_path.is_file():
        raise ConfigProfileError(f"config profile {label} must be a regular file")
    try:
        raw_bytes = profile_path.read_bytes()
    except OSError as exc:
        raise ConfigProfileError(
            f"failed to read config profile {label}: {type(exc).__name__}"
        ) from None
    if len(raw_bytes) > MAX_CONFIG_PROFILE_BYTES:
        raise ConfigProfileError(
            f"config profile {label} exceeds {MAX_CONFIG_PROFILE_BYTES} bytes"
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigProfileError(f"config profile {label} is not UTF-8 text") from None
    try:
        loaded = safe_load_unique(text)
    except yaml.YAMLError as exc:
        raise ConfigProfileError(
            f"failed to parse config profile {label}: {redacted_yaml_error(exc)}"
        ) from None
    values = validate_profile_mapping(loaded, source=f"config profile {label}")
    return ConfigProfile(values=values, source=config_profile_source_record(profile_path, raw_bytes))


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (is_junction is not None and is_junction())


def parse_backend_shorthand(spec: str, *, api_key_env: str | None = None) -> dict[str, Any]:
    """Expand ``--backend TYPE[:MODEL]`` into a single backend mapping.

    ``codex`` (alone) selects the validated engineering-preview lane.  Other
    types need a model, e.g. ``openai:gpt-4.1`` or ``ollama:llama3.1``.
    ``api_key_env`` adds an env var reference for backends that accept one.
    The result still goes through ``Config`` validation and the backend
    registry, so this parser grants no backend a type ``Config`` refuses.
    """

    if not isinstance(spec, str) or not spec.strip():
        raise ConfigProfileError("--backend must be TYPE or TYPE:MODEL")
    if redact_sensitive_text(spec) != spec:
        raise ConfigProfileError("--backend must not contain secret-looking text")
    backend_type, sep, model = spec.strip().partition(":")
    if _SHORTHAND_TYPE_RE.fullmatch(backend_type) is None:
        raise ConfigProfileError("--backend TYPE must be a lower-case backend type such as 'openai'")
    if backend_type == "custom":
        raise ConfigProfileError(
            "--backend cannot select a custom backend; declare it in a config profile"
        )
    if sep and not model:
        raise ConfigProfileError("--backend TYPE:MODEL needs a model after ':'")
    if backend_type == "codex":
        backend = dict(_CODEX_PREVIEW_BACKEND)
        if model:
            backend["model"] = model
    elif not model:
        raise ConfigProfileError(f"--backend {backend_type} needs a model, as {backend_type}:MODEL")
    else:
        backend = {"type": backend_type, "model": model}
        if backend_type == "ollama":
            # Shorthand replaces the entire backend. Pin loopback independently of OLLAMA_HOST.
            from libreevolve.llm.ollama import DEFAULT_OLLAMA_HOST

            backend["host"] = DEFAULT_OLLAMA_HOST
    if api_key_env is not None:
        if backend_type not in _API_KEY_ENV_BACKEND_TYPES:
            raise ConfigProfileError(
                f"--api-key-env is not supported for the {backend_type} backend"
            )
        backend["api_key_env"] = validate_env_reference_name("--api-key-env", api_key_env)
    return backend


def merge_config_layers(*layers: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge config mappings by top-level key; later layers replace earlier values whole."""

    merged: dict[str, Any] = {}
    for layer in layers:
        if layer is None:
            continue
        if not isinstance(layer, Mapping):
            raise ConfigProfileError("config layers must be mappings")
        merged.update(layer)
    return merged


def build_effective_config_mapping(
    problem_config: Mapping[str, Any] | None,
    *,
    profile: ConfigProfile | Mapping[str, Any] | None = None,
    backend: str | None = None,
    api_key_env: str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Layer problem ``config.yaml`` < profile < ``--backend`` < explicit CLI overrides.

    Every layer is scanned for literal credentials before merging.  ``None``
    override values mean "flag not given" and are dropped.  The result is a
    plain mapping for ``Config(**...)``; with no profile, backend or overrides
    it equals ``problem_config``, so default runs are unchanged.
    """

    base = validate_profile_mapping(problem_config, source="config.yaml")
    profile_values: Mapping[str, Any] | None
    if isinstance(profile, ConfigProfile):
        profile_values = profile.values
    elif profile is not None:
        profile_values = validate_profile_mapping(profile, source="config profile")
    else:
        profile_values = None
    if api_key_env is not None and backend is None:
        raise ConfigProfileError("--api-key-env requires --backend")
    backend_layer = (
        {"backends": [parse_backend_shorthand(backend, api_key_env=api_key_env)]}
        if backend is not None
        else None
    )
    explicit = {key: value for key, value in (overrides or {}).items() if value is not None}
    reject_literal_credentials(explicit, source="CLI overrides")
    return merge_config_layers(base, profile_values, backend_layer, explicit)


def credential_env_references(
    backends: object,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Report each backend's ``*_env`` references and whether each is set.

    Values are never read into the record: only the variable name and a
    ``present`` flag, so the record is safe for manifests and doctor output.
    """

    env = os.environ if environ is None else environ
    references: list[dict[str, Any]] = []
    if isinstance(backends, list):
        for index, backend in enumerate(backends):
            if not isinstance(backend, Mapping):
                continue
            for key in sorted(k for k in backend if isinstance(k, str)):
                if not _normalized_key(key).endswith(ENV_REFERENCE_SUFFIXES):
                    continue
                name = backend[key]
                if not _is_safe_env_reference_name(name):
                    continue
                value = env.get(name)
                references.append(
                    {
                        "backend_index": index,
                        "type": backend.get("type"),
                        "field": key,
                        "env_var": name,
                        "present": isinstance(value, str) and bool(value.strip()),
                    }
                )
    return {"schema": CREDENTIAL_ENV_REFERENCES_SCHEMA, "references": references}


def apply_cli_config_layers(
    problem_config: Mapping[str, Any],
    config_source: Mapping[str, Any],
    *,
    allowed_keys: set[str] | frozenset[str],
    profile_path: str | os.PathLike[str] | None = None,
    backend: str | None = None,
    api_key_env: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply ``--config`` / ``--backend`` / ``--api-key-env`` to a problem config.

    Always scans the problem's ``config.yaml`` mapping for literal credentials.
    With no flag given it returns both inputs unchanged (copied), so default
    runs and their manifests are byte-identical.  Otherwise the profile's
    top-level keys must be ``Config`` fields (``problem_name`` excluded, as for
    ``config.yaml``) and the returned provenance gains ``profile`` (file name,
    sha256, bytes) and ``backend_override`` (type, model and env var *name*)
    entries.  Explicit CLI limit flags are applied by the caller, after this.
    """

    reject_literal_credentials(problem_config, source="config.yaml")
    source = dict(config_source)
    if profile_path is None and backend is None and api_key_env is None:
        return dict(problem_config), source
    profile = load_config_profile(profile_path) if profile_path is not None else None
    if profile is not None:
        label = f"config profile {profile.source['path']}"
        unknown = sorted(set(profile.values) - set(allowed_keys))
        if unknown:
            shown = ", ".join(repr(redact_sensitive_text(key)) for key in unknown)
            raise ConfigProfileError(f"Unknown config keys in {label}: {shown}")
        if "problem_name" in profile.values:
            raise ConfigProfileError(
                f"{label} problem_name is not used by the CLI; use --run-name "
                "to choose the run directory"
            )
        source["profile"] = dict(profile.source)
    merged = build_effective_config_mapping(
        problem_config, profile=profile, backend=backend, api_key_env=api_key_env
    )
    if backend is not None:
        selected = merged["backends"][0]
        source["backend_override"] = {
            "type": selected["type"],
            "model": selected["model"],
            "api_key_env": selected.get("api_key_env"),
        }
    return merged, source
