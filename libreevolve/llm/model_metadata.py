"""Opt-in, metadata-only provider lookups; no doctor or generation integration.

A deadline bounds the caller's wait, including client setup. A timed-out daemon
worker may continue until the provider transport's own timeout expires; injected
clients must also enforce their own transport timeout for resource cleanup.
"""

from __future__ import annotations

import math
import os
import queue
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from libreevolve.core.config import _validate_ollama_config_host
from libreevolve.llm.client_context import validate_backend_client_context
from libreevolve.llm.ensemble import validate_backend_model_id

Status = Literal[
    "ok", "not_found", "unavailable", "unauthorized",
    "malformed_response", "invalid_configuration", "timeout",
]


@dataclass(frozen=True)
class ModelMetadata:
    """Safe lookup outcome; absent metadata is unknown, never inferred."""

    status: Status
    family: str | None = None
    context_size: int | None = None


def _field(value: object, name: str) -> object:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _build(provider: str, timeout: float, options: dict, environ: Mapping[str, str]) -> object:
    if provider == "openai":
        from libreevolve.llm.openai import _load_openai_sdk
        from libreevolve.llm.openai_compat import resolve_openai_client_settings

        settings = resolve_openai_client_settings(environ=environ, **options)
        return _load_openai_sdk().OpenAI(
            api_key=settings.api_key, timeout=timeout, max_retries=0,
            **settings.client_context(),
        )
    if provider == "anthropic":
        from libreevolve.llm.anthropic import _load_anthropic_sdk, _validate_env_name

        key_name = _validate_env_name(options.get("api_key_env", "ANTHROPIC_API_KEY"))
        key = environ.get(key_name, "")
        if not key.strip():
            raise ValueError("missing credential")
        return _load_anthropic_sdk().Anthropic(api_key=key, timeout=timeout, max_retries=0)
    if provider == "gemini":
        from libreevolve.llm.gemini import (
            _build_client, _resolve_api_key, validate_gemini_api_version,
        )

        key, _ = _resolve_api_key(None, environ)
        version = validate_gemini_api_version(options.get("api_version", "v1beta"))
        return _build_client(key, api_version=version, timeout_sec=timeout)
    from libreevolve.llm.ollama import _load_ollama_sdk, resolve_ollama_host

    host = resolve_ollama_host(options["host"], environ=environ)
    return _load_ollama_sdk().Client(host=host, timeout=timeout)


def _parse(provider: str, model: str, reply: object) -> ModelMetadata:
    if provider == "ollama":
        entries = _field(reply, "models")
        if not isinstance(entries, (list, tuple)):
            return ModelMetadata("malformed_response")
        match = None
        for entry in entries:
            name = _field(entry, "model") or _field(entry, "name")
            if not isinstance(name, str) or not name:
                return ModelMetadata("malformed_response")
            if name == model:
                match = entry
                break
        if match is None:
            return ModelMetadata("not_found")
        details = _field(match, "details")
        family = _field(details, "family") if details is not None else None
        size = None
    else:
        name = _field(reply, "name" if provider == "gemini" else "id")
        if not isinstance(name, str) or not name:
            return ModelMetadata("malformed_response")
        if provider == "gemini" and name.startswith("models/"):
            name = name[7:]
        if name != (model.removeprefix("models/") if provider == "gemini" else model):
            return ModelMetadata("not_found")
        family = _field(reply, "family")
        size = _field(reply, "input_token_limit" if provider == "gemini" else "context_window")
    if family is not None and (
        not isinstance(family, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", family) is None
    ):
        return ModelMetadata("malformed_response")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size <= 0):
        return ModelMetadata("malformed_response")
    return ModelMetadata("ok", family, size)


def lookup_model(
    provider: str,
    model: str,
    *,
    client: object | None = None,
    timeout_sec: float = 10.0,
    host: str | None = None,
    api_key_env: str | None = None,
    base_url: str | None = None,
    organization: str | None = None,
    project: str | None = None,
    api_version: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ModelMetadata:
    """Look up one exact model using a bounded metadata request.

    Injected clients use the same provider methods as SDK clients. An explicit
    loopback host is required for Ollama even with an injected client.
    """
    try:
        if provider not in {"openai", "anthropic", "gemini", "ollama"}:
            return ModelMetadata("invalid_configuration")
        validate_backend_model_id(model)
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, (int, float))
            or not math.isfinite(timeout_sec)
            or not 0 < timeout_sec <= 60
        ):
            return ModelMetadata("invalid_configuration")
        options = {
            k: v for k, v in {
                "host": host, "api_key_env": api_key_env, "base_url": base_url,
                "organization": organization, "project": project, "api_version": api_version,
            }.items() if v is not None
        }
        validate_backend_client_context({"type": provider, **options})
        allowed = {
            "openai": {"api_key_env", "base_url", "organization", "project"},
            "anthropic": {"api_key_env"}, "gemini": {"api_version"}, "ollama": {"host"},
        }[provider]
        if set(options) - allowed:
            return ModelMetadata("invalid_configuration")
        if provider == "ollama":
            _validate_ollama_config_host("backend", options)
    except Exception:
        return ModelMetadata("invalid_configuration")

    results: queue.Queue[ModelMetadata] = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            active = client if client is not None else _build(
                provider, timeout_sec, options, os.environ if environ is None else environ
            )
            if provider in {"openai", "anthropic"}:
                reply = active.models.retrieve(model)
            elif provider == "gemini":
                reply = active.models.get(model=model)
            else:
                reply = active.list()
            try:
                result = _parse(provider, model, reply)
            except Exception:
                result = ModelMetadata("malformed_response")
        except ImportError:
            result = ModelMetadata("unavailable")
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status is None:
                status = getattr(exc, "code", None)
            if status in (401, 403):
                result = ModelMetadata("unauthorized")
            elif status == 404:
                result = ModelMetadata("not_found")
            elif isinstance(exc, TimeoutError):
                result = ModelMetadata("timeout")
            elif isinstance(exc, ValueError):
                result = ModelMetadata("invalid_configuration")
            else:
                result = ModelMetadata("unavailable")
        results.put(result)

    threading.Thread(target=worker, daemon=True).start()
    try:
        return results.get(timeout=timeout_sec)
    except queue.Empty:
        return ModelMetadata("timeout")
