"""Opt-in local write-through memoization for direct LLMBackend calls."""

from __future__ import annotations

from collections import OrderedDict
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
import re
import sys
from time import time
from typing import TypedDict

from libreevolve.core.jsonl import (
    _locked_jsonl_paths,
    append_strict_jsonl,
    strict_json_dumps,
    strict_json_loads_object,
)
from libreevolve.core.prompt_table_export import write_atomic_jsonl_records
from libreevolve.llm.base import LLMBackend
from libreevolve.llm.codex_cli import CodexCLIBackend


# A second limit keeps a few long completions from dominating a local cache.
_MAX_BYTES = 16 * 1024 * 1024
_PARAMETER_FIELDS = (
    "params", "request_parameters", "sampling_parameters", "backend_defaults", "ollama_options",
)


class _Row(TypedDict):
    key: str
    created: float
    response: str


_Entries = OrderedDict[str, tuple[_Row, int]]


def _zero_temperature(settings: dict[str, object], kwargs: dict[str, object]) -> bool:
    # Some adapters ignore call-time overrides. An unknown provider default
    # or any conflicting value must not be masked by temperature=0 elsewhere.
    for field in ("request_parameters", "sampling_parameters"):
        configured = settings.get(field)
        if isinstance(configured, dict) and "temperature" not in configured:
            return False
    found = False
    for source in (settings, kwargs):
        for params in (source, *(source.get(field) for field in _PARAMETER_FIELDS)):
            if isinstance(params, dict) and "temperature" in params:
                temperature = params["temperature"]
                if type(temperature) not in (int, float) or temperature != 0:
                    return False
                found = True
    return found


def _request_key(
    inner: LLMBackend, prompt: str, kwargs: dict[str, object], allow_stochastic: bool
) -> str | None:
    # Codex ignores generate kwargs and exposes no effective temperature.
    if not allow_stochastic and isinstance(inner, CodexCLIBackend):
        return None
    settings: dict[str, object] = {
        field: getattr(inner, field, None)
        for field in ("model", "role", "system_prompt", "client_context", *_PARAMETER_FIELDS)
    }
    if hasattr(inner, "temperature"):
        settings["temperature"] = getattr(inner, "temperature")
    if not allow_stochastic and not _zero_temperature(settings, kwargs):
        return None

    role_policy = getattr(inner, "prompt_role_policy_for_role", None)
    if callable(role_policy):
        settings["role_policy"] = role_policy(kwargs.get("role") or "mutation")
    try:
        canonical = strict_json_dumps(
            [inner.name, settings, kwargs, prompt], sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError, RecursionError):
        # Opaque options (e.g. callbacks) have no stable identity across runs.
        return None
    return sha256(canonical.encode("utf-8")).hexdigest()


def _serialized_size(row: _Row) -> int:
    # Match write_atomic_jsonl_records, even for input with unescaped Unicode.
    return len(strict_json_dumps(row)) + 1  # ASCII JSON plus newline


def _parse_row(line: bytes) -> _Row:
    row = strict_json_loads_object(line.decode("utf-8"))
    if (
        row.keys() != {"key", "created", "response"}
        or not isinstance(row["key"], str)
        or not re.fullmatch("[0-9a-f]{64}", row["key"])
        or type(row["created"]) not in (int, float)
        or not isinstance(row["response"], str)
        or not row["response"].strip()
    ):
        raise ValueError("invalid memo entry")
    return _Row(key=row["key"], created=row["created"], response=row["response"])


class MemoizingLLMBackend:
    """Cache exact text responses in a private, dedicated JSONL file.

    Use a different path for each configuration not reflected in public backend
    settings or generate kwargs (e.g. hidden system instructions). Responses
    are plaintext. Missing or nonzero temperature bypasses the cache unless
    stochastic reuse is explicitly enabled. Hits never refresh the write TTL.
    """

    def __init__(
        self,
        inner: LLMBackend,
        cache_path: Path,
        max_entries: int = 5000,
        *,
        ttl_seconds: float = 86400,
        allow_stochastic_memo: bool = False,
    ) -> None:
        if type(max_entries) is not int or max_entries <= 0:
            raise ValueError("max_entries must be a positive integer")
        if type(ttl_seconds) not in (int, float) or not 0 < ttl_seconds <= sys.float_info.max:
            raise ValueError("ttl_seconds must be finite and positive")
        if type(allow_stochastic_memo) is not bool:
            raise ValueError("allow_stochastic_memo must be a boolean")
        self.inner = inner
        self.cache_path = Path(cache_path)
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.allow_stochastic_memo = allow_stochastic_memo
        self._hit = ContextVar[bool]("memo_hit", default=False)

    @property
    def name(self) -> str:
        return self.inner.name

    @property
    def memo_hit(self) -> bool:
        """Whether this context's most recent generate call reused a response."""
        return self._hit.get()

    def generate(self, prompt: str, **kwargs: object) -> str:
        self._hit.set(False)
        key = _request_key(self.inner, prompt, kwargs, self.allow_stochastic_memo)
        if key is None:
            return self.inner.generate(prompt, **kwargs)

        # Serialize misses too: a simultaneous rerun should not pay for a
        # second generation. The sibling lock survives atomic replacement.
        with _locked_jsonl_paths(self.cache_path):
            entries = self._load()
            if key in entries:
                self._hit.set(True)
                return entries[key][0]["response"]

            response = self.inner.generate(prompt, **kwargs)
            if isinstance(response, str) and len(response) <= _MAX_BYTES and response.strip():
                row = _Row(key=key, created=time(), response=response)
                size = _serialized_size(row)
                if size <= _MAX_BYTES:
                    entries[key] = (row, size)
                    self._trim(entries)
                    self._save(entries)
            return response

    def _load(self) -> _Entries:
        entries: _Entries = OrderedDict()
        try:
            stream = self.cache_path.open("rb")
        except FileNotFoundError:
            return entries
        now = time()
        count = 0
        with stream:
            for count, line in enumerate(stream, start=1):
                try:
                    row = _parse_row(line)
                except (ValueError, RecursionError):
                    # Retain evidence of corruption, never a partial response.
                    append_strict_jsonl(
                        self.cache_path.with_name(self.cache_path.name + ".quarantine.jsonl"),
                        {"line": count, "bytes": len(line), "sha256": sha256(line).hexdigest()},
                    )
                    continue
                if now - self.ttl_seconds < row["created"] <= now:
                    key = row["key"]
                    entries[key] = (row, _serialized_size(row))
                    entries.move_to_end(key)
            input_bytes = stream.tell()
        self._trim(entries)
        if len(entries) != count or input_bytes > _MAX_BYTES:
            self._save(entries)
        return entries

    def _trim(self, entries: _Entries) -> None:
        total = sum(size for _, size in entries.values())
        while len(entries) > self.max_entries or total > _MAX_BYTES:
            _, (_, size) = entries.popitem(last=False)
            total -= size

    def _save(self, entries: _Entries) -> None:
        write_atomic_jsonl_records(self.cache_path, [row for row, _ in entries.values()])
