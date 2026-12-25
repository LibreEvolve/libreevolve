"""Bounded compile/syntax self-repair micro-turns for invalid mutations.

AlphaEvolve (arXiv:2506.13131, Section 2.3) and DeepEvolve feed a clear
build error back to the model before discarding a broken candidate. This
module provides the pieces of that repair turn without wiring it into the
search loop:

* **Error classification.** Diff-apply failures, Python syntax/AST failures
  and compiler failures (C, Rust, Verilog) become typed :class:`RepairError`
  records that keep the exact compiler or diff message. Every message passes
  through :func:`sanitize_error_text`: line endings are normalized, secrets
  are removed with :func:`libreevolve.core.redaction.redact_sensitive_text`,
  caller-named paths (for example a held-out directory or a temporary build
  directory) are replaced, and the result is trimmed to a fixed size.
* **Repair prompt.** :func:`build_repair_prompt` shows the original parent,
  the failed child and the sanitized error. Prompt text never includes
  held-out data: only what the caller passes in.
* **Repair loop.** :func:`run_self_repair` makes at most
  ``max_repair_attempts`` (0 to 2) calls through an injected ``call_llm``
  and an injected validator. It stops on the first valid repair, asks an
  injected budget guard (for example :func:`run_budget_guard` around
  :class:`~libreevolve.core.budget.RunBudget`) before every call, and
  reports usage under the ``repair`` role, separately from mutation usage.

``max_repair_attempts`` defaults to 0, which makes no call and leaves the
caller's behaviour unchanged. Nothing here runs candidate code; the optional
:class:`SubprocessCompileRunner` runs a caller-chosen compiler in a temporary
directory, which is local execution and not a security sandbox.
"""

from __future__ import annotations

import ast
import hashlib
import math
import os
import re
import subprocess
import tempfile
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from libreevolve.core.diff import FuzzyMatchPolicy, apply_diff_detailed
from libreevolve.core.redaction import redact_sensitive_text

__all__ = [
    "DEFAULT_MAX_CODE_CHARS",
    "DEFAULT_MAX_ERROR_CHARS",
    "MAX_REPAIR_ATTEMPTS_LIMIT",
    "REDACTED_PATH",
    "REPAIR_ROLE",
    "SELF_REPAIR_SCHEMA",
    "BudgetGuard",
    "CompileResult",
    "CompileRunner",
    "RepairAttempt",
    "RepairError",
    "RepairLLMReply",
    "RepairPrompt",
    "RepairRoleBudget",
    "RepairUsage",
    "RepairValidation",
    "RepairValidator",
    "SelfRepairConfig",
    "SelfRepairOutcome",
    "SubprocessCompileRunner",
    "build_repair_prompt",
    "classify_compile_failure",
    "classify_diff_apply_failure",
    "classify_python_syntax",
    "extract_repaired_source",
    "make_compile_validator",
    "make_python_syntax_validator",
    "run_budget_guard",
    "run_self_repair",
    "sanitize_error_text",
]

SELF_REPAIR_SCHEMA = "libreevolve.self_repair.v1"
REPAIR_ROLE = "repair"
MAX_REPAIR_ATTEMPTS_LIMIT = 2
DEFAULT_MAX_ERROR_CHARS = 2_000
DEFAULT_MAX_CODE_CHARS = 60_000
REDACTED_PATH = "[REDACTED_PATH]"

RepairErrorKind = Literal["diff_apply", "syntax", "compile"]
RepairLanguage = Literal["python", "c", "rust", "verilog", "text"]
RepairMode = Literal["diff", "full_rewrite"]
OutcomeStatus = Literal["disabled", "repaired", "exhausted", "budget_refused"]
AttemptStatus = Literal["repaired", "failed"]

_LANGUAGES: frozenset[str] = frozenset({"python", "c", "rust", "verilog", "text"})
_COMPILED_LANGUAGES: frozenset[str] = frozenset({"c", "rust", "verilog"})
_MIN_TRIM_CHARS = 64
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PATH_TOKEN = re.compile(r"[^\s\"'<>|`]+")
_HELD_OUT_MARKER = re.compile(r"(?i)held[-_]?out")
_FENCED_BLOCK = re.compile(r"```[A-Za-z0-9_.:+-]*[ \t]*\n(.*?)\n```", re.DOTALL)

# First diagnostic location per toolchain. Matching only picks the summary;
# the full sanitized message is always kept.
_GCC_CLANG = re.compile(
    r"^(?P<file>[^\n:]+):(?P<line>\d+):(?:(?P<col>\d+):)?\s*"
    r"(?:fatal\s+)?error:\s*(?P<msg>[^\n]*)",
    re.MULTILINE,
)
_RUSTC_ERROR = re.compile(r"^error(?:\[(?P<code>E\d{4})\])?:\s*(?P<msg>[^\n]*)", re.MULTILINE)
_RUSTC_LOCATION = re.compile(
    r"^\s*-->\s*(?P<file>[^\n:]+):(?P<line>\d+):(?P<col>\d+)", re.MULTILINE
)
_VERILATOR = re.compile(
    r"^%Error(?:-[A-Z0-9_]+)?:\s*(?P<file>[^\n:]+):(?P<line>\d+):(?:(?P<col>\d+):)?"
    r"\s*(?P<msg>[^\n]*)",
    re.MULTILINE,
)
_IVERILOG = re.compile(
    r"^(?P<file>[^\n:]+):(?P<line>\d+):\s*(?:error:\s*)?(?P<msg>[^\n]*error[^\n]*)",
    re.MULTILINE | re.IGNORECASE,
)

_DIFF_HINTS: Mapping[str, str] = {
    "search_not_found": (
        "a SEARCH block does not match the current program text exactly; copy "
        "the SEARCH text verbatim from the program shown"
    ),
    "ambiguous_search_match": (
        "a SEARCH block matches more than one place; include enough "
        "surrounding lines to make it unique"
    ),
    "no_valid_changes": "the edit produced no change to the program",
    "fuzzy_match_bounds_exceeded": "a SEARCH block is too large to match",
    "fuzzy_reindent_unsafe": (
        "a REPLACE block is indented less than its SEARCH block; keep "
        "indentation consistent"
    ),
}


def _require_int(value: object, name: str, *, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"between {minimum} and {maximum}" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{name} must be {bound}")
    return value


def _optional_limit(value: object, name: str, *, number: bool = False) -> None:
    if value is None:
        return
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number or None")
    if number:
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a positive finite number or None")
        return
    if not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int or None")


# --------------------------------------------------------------------------
# Configuration and accounting
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RepairRoleBudget:
    """Spend limits for the ``repair`` role; ``None`` means no repair-specific cap.

    :func:`run_self_repair` enforces these against the repair spend already
    recorded (``spent_before``) plus the spend of the current loop.
    :meth:`run_budget_role_limits` gives the matching
    :class:`~libreevolve.core.budget.RunBudget` per-role limit entries, so a
    run can enforce the same caps run-wide.
    """

    max_calls: int | None = None
    max_tokens: int | None = None
    max_cost_microusd: int | None = None
    max_seconds: float | None = None

    def __post_init__(self) -> None:
        _optional_limit(self.max_calls, "RepairRoleBudget.max_calls")
        _optional_limit(self.max_tokens, "RepairRoleBudget.max_tokens")
        _optional_limit(self.max_cost_microusd, "RepairRoleBudget.max_cost_microusd")
        _optional_limit(self.max_seconds, "RepairRoleBudget.max_seconds", number=True)

    def refusal(self, spent: "RepairUsage") -> str | None:
        """Return why another repair call is refused, or ``None`` if allowed."""
        if self.max_calls is not None and spent.calls >= self.max_calls:
            return "repair_role_calls_exhausted"
        if self.max_tokens is not None and spent.tokens >= self.max_tokens:
            return "repair_role_tokens_exhausted"
        if self.max_cost_microusd is not None:
            if spent.cost_microusd is None and spent.calls > 0:
                # Unknown charges cannot be shown to be under a dollar cap.
                return "repair_role_cost_unknown"
            if (spent.cost_microusd or 0) >= self.max_cost_microusd:
                return "repair_role_cost_exhausted"
        if self.max_seconds is not None and spent.seconds >= self.max_seconds:
            return "repair_role_seconds_exhausted"
        return None

    def run_budget_role_limits(self) -> dict[str, dict[str, int | float]]:
        """Return ``RunBudget`` per-role limit maps for the ``repair`` role."""
        limits: dict[str, dict[str, int | float]] = {}
        if self.max_tokens is not None:
            limits["llm_role_token_limits"] = {REPAIR_ROLE: self.max_tokens}
        if self.max_cost_microusd is not None:
            limits["llm_role_cost_microusd_limits"] = {REPAIR_ROLE: self.max_cost_microusd}
        if self.max_seconds is not None:
            limits["llm_role_seconds_limits"] = {REPAIR_ROLE: float(self.max_seconds)}
        return limits

    def to_record(self) -> dict:
        return {
            "max_calls": self.max_calls,
            "max_tokens": self.max_tokens,
            "max_cost_microusd": self.max_cost_microusd,
            "max_seconds": self.max_seconds,
        }


@dataclass(frozen=True)
class SelfRepairConfig:
    """Settings for the self-repair micro-turn.

    ``max_repair_attempts`` is 0 (disabled, the default), 1 or 2.
    ``repair_role_budget`` optionally caps repair spend. These live here until
    the loop wiring adds matching ``Config`` fields.
    """

    max_repair_attempts: int = 0
    repair_role_budget: RepairRoleBudget | None = None
    max_error_chars: int = DEFAULT_MAX_ERROR_CHARS
    max_code_chars: int = DEFAULT_MAX_CODE_CHARS

    def __post_init__(self) -> None:
        _require_int(
            self.max_repair_attempts,
            "SelfRepairConfig.max_repair_attempts",
            minimum=0,
            maximum=MAX_REPAIR_ATTEMPTS_LIMIT,
        )
        if self.repair_role_budget is not None and not isinstance(
            self.repair_role_budget, RepairRoleBudget
        ):
            raise TypeError("SelfRepairConfig.repair_role_budget must be a RepairRoleBudget")
        _require_int(
            self.max_error_chars, "SelfRepairConfig.max_error_chars", minimum=_MIN_TRIM_CHARS
        )
        _require_int(
            self.max_code_chars, "SelfRepairConfig.max_code_chars", minimum=_MIN_TRIM_CHARS
        )

    @property
    def enabled(self) -> bool:
        return self.max_repair_attempts > 0

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "SelfRepairConfig":
        """Build a config from plain data, rejecting unknown keys."""
        if not isinstance(values, Mapping):
            raise TypeError("self-repair settings must be a mapping")
        allowed = {"max_repair_attempts", "repair_role_budget", "max_error_chars", "max_code_chars"}
        unknown = sorted(str(key) for key in values if key not in allowed)
        if unknown:
            raise ValueError(f"unknown self-repair settings: {', '.join(unknown)}")
        kwargs = dict(values)
        budget = kwargs.get("repair_role_budget")
        if budget is not None and not isinstance(budget, RepairRoleBudget):
            if not isinstance(budget, Mapping):
                raise TypeError("repair_role_budget must be a mapping or None")
            budget_keys = {"max_calls", "max_tokens", "max_cost_microusd", "max_seconds"}
            unknown_budget = sorted(str(key) for key in budget if key not in budget_keys)
            if unknown_budget:
                raise ValueError(f"unknown repair_role_budget keys: {', '.join(unknown_budget)}")
            kwargs["repair_role_budget"] = RepairRoleBudget(**dict(budget))  # type: ignore[arg-type]
        return cls(**kwargs)  # type: ignore[arg-type]

    def to_record(self) -> dict:
        return {
            "max_repair_attempts": self.max_repair_attempts,
            "repair_role_budget": (
                None if self.repair_role_budget is None else self.repair_role_budget.to_record()
            ),
            "max_error_chars": self.max_error_chars,
            "max_code_chars": self.max_code_chars,
        }


@dataclass(frozen=True)
class RepairUsage:
    """Repair-role LLM usage. ``cost_microusd`` is ``None`` when unknown."""

    calls: int = 0
    provider_attempts: int = 0
    tokens: int = 0
    cost_microusd: int | None = 0
    seconds: float = 0.0

    def __post_init__(self) -> None:
        _require_int(self.calls, "RepairUsage.calls", minimum=0)
        _require_int(self.provider_attempts, "RepairUsage.provider_attempts", minimum=0)
        _require_int(self.tokens, "RepairUsage.tokens", minimum=0)
        if self.cost_microusd is not None:
            _require_int(self.cost_microusd, "RepairUsage.cost_microusd", minimum=0)
        seconds = self.seconds
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds)
            or seconds < 0
        ):
            raise ValueError("RepairUsage.seconds must be a finite non-negative number")

    def plus(self, other: "RepairUsage") -> "RepairUsage":
        cost = (
            None
            if self.cost_microusd is None or other.cost_microusd is None
            else self.cost_microusd + other.cost_microusd
        )
        return RepairUsage(
            calls=self.calls + other.calls,
            provider_attempts=self.provider_attempts + other.provider_attempts,
            tokens=self.tokens + other.tokens,
            cost_microusd=cost,
            seconds=float(self.seconds) + float(other.seconds),
        )

    def to_record(self) -> dict:
        return {
            "role": REPAIR_ROLE,
            "calls": self.calls,
            "provider_attempts": self.provider_attempts,
            "tokens": self.tokens,
            "cost_microusd": self.cost_microusd,
            "cost_known": self.cost_microusd is not None,
            "seconds": round(float(self.seconds), 6),
        }


# --------------------------------------------------------------------------
# Error sanitizing and classification
# --------------------------------------------------------------------------


def _path_variants(path: str) -> list[str]:
    variants = {path, path.replace("\\", "/"), path.replace("/", "\\")}
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        real = path
    variants.update({real, real.replace("\\", "/")})
    # macOS exposes temporary directories under both /var and /private/var.
    for value in list(variants):
        if value.startswith("/private/var/"):
            variants.add(value[len("/private") :])
        elif value.startswith("/var/"):
            variants.add("/private" + value)
    return sorted((v.rstrip("/\\") for v in variants if len(v.rstrip("/\\")) > 1), key=len, reverse=True)


def _redact_held_out_token(match: re.Match[str]) -> str:
    token = match.group(0)
    return REDACTED_PATH if _HELD_OUT_MARKER.search(token) else token


def _trim_middle(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    marker = f"\n... [{omitted} chars truncated] ...\n"
    keep = max(max_chars - len(marker), 0)
    head = keep * 2 // 3
    tail = keep - head
    return text[:head] + marker + (text[len(text) - tail :] if tail else "")


def sanitize_error_text(
    text: object,
    *,
    max_chars: int = DEFAULT_MAX_ERROR_CHARS,
    redact_paths: Sequence[str] = (),
) -> str:
    """Normalize, redact and trim compiler or diff output for prompts and records.

    Line endings become ``\\n``; control characters other than tab and newline
    are dropped; secrets are removed with the repository's redaction grammar;
    every path in ``redact_paths`` (in ``/``, ``\\`` and resolved spellings) and
    any path naming a held-out directory becomes ``[REDACTED_PATH]``. Text
    longer than ``max_chars`` keeps its head and tail around a truncation
    marker, so the first diagnostic and the final summary both survive.
    """
    _require_int(max_chars, "max_chars", minimum=_MIN_TRIM_CHARS)
    if isinstance(text, bytes):
        value = text.decode("utf-8", errors="replace")
    else:
        value = "" if text is None else str(text)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = _CONTROL_CHARS.sub("", value)
    value = redact_sensitive_text(value)
    for raw in redact_paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        for variant in _path_variants(raw):
            value = value.replace(variant, REDACTED_PATH)
    value = _PATH_TOKEN.sub(_redact_held_out_token, value)
    return _trim_middle(value.strip("\n"), max_chars)


@dataclass(frozen=True)
class RepairError:
    """A typed, actionable error that a repair turn can address.

    ``message`` is the sanitized exact toolchain output; ``summary`` is a one
    line description of the first diagnostic. ``line`` and ``column`` are
    1-based when known.
    """

    kind: RepairErrorKind
    language: RepairLanguage
    code: str
    summary: str
    message: str
    file: str | None = None
    line: int | None = None
    column: int | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("diff_apply", "syntax", "compile"):
            raise ValueError(f"unknown repair error kind: {self.kind!r}")
        if self.language not in _LANGUAGES:
            raise ValueError(f"unknown repair language: {self.language!r}")
        for name in ("code", "summary", "message"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"RepairError.{name} must be a str")
        for name in ("line", "column"):
            value = getattr(self, name)
            if value is not None:
                _require_int(value, f"RepairError.{name}", minimum=0)

    def location(self) -> str:
        parts = [self.file or "<program>"]
        if self.line is not None:
            parts.append(str(self.line))
            if self.column is not None:
                parts.append(str(self.column))
        return ":".join(parts)

    def to_record(self) -> dict:
        return {
            "kind": self.kind,
            "language": self.language,
            "code": self.code,
            "summary": self.summary,
            "message": self.message,
            "file": self.file,
            "line": self.line,
            "column": self.column,
        }


def _clean_summary(text: str, max_chars: int) -> str:
    first = text.split("\n", 1)[0].strip()
    return _trim_middle(first, min(max_chars, 300))


def _clean_file(name: str | None, redact_paths: Sequence[str], max_chars: int) -> str | None:
    if name is None:
        return None
    cleaned = sanitize_error_text(name.strip(), max_chars=max_chars, redact_paths=redact_paths)
    return cleaned or None


def classify_diff_apply_failure(
    error_code: str,
    *,
    detail: str = "",
    max_chars: int = DEFAULT_MAX_ERROR_CHARS,
    redact_paths: Sequence[str] = (),
) -> RepairError:
    """Describe a SEARCH/REPLACE application failure (``DiffApplication.error``)."""
    if not isinstance(error_code, str) or not error_code.strip():
        raise ValueError("error_code must be a non-empty str")
    code = sanitize_error_text(error_code.strip(), max_chars=max_chars, redact_paths=redact_paths)
    base = code.split(":", 1)[0]
    hint = _DIFF_HINTS.get(base)
    if hint is None and base == "skeleton_violation":
        hint = "an edit touches text outside the editable EVOLVE-BLOCK regions"
    if hint is None:
        hint = "the edit could not be applied"
    lines = [f"diff application failed: {code}", f"hint: {hint}"]
    if detail:
        lines.append(sanitize_error_text(detail, max_chars=max_chars, redact_paths=redact_paths))
    message = sanitize_error_text("\n".join(lines), max_chars=max_chars, redact_paths=())
    return RepairError(
        kind="diff_apply",
        language="text",
        code=code,
        summary=_clean_summary(f"{code}: {hint}", max_chars),
        message=message,
    )


def classify_python_syntax(
    source: str,
    *,
    filename: str = "program.py",
    max_chars: int = DEFAULT_MAX_ERROR_CHARS,
    redact_paths: Sequence[str] = (),
) -> RepairError | None:
    """Return a syntax error record for ``source``, or ``None`` if it parses.

    Parsing uses :func:`ast.parse` only; the code is never executed.
    ``\\r\\n`` line endings are accepted.
    """
    if not isinstance(source, str):
        raise TypeError("source must be a str")
    text = source.replace("\r\n", "\n").replace("\r", "\n")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            ast.parse(text, filename=filename)
    except SyntaxError as exc:
        name = type(exc).__name__
        line = exc.lineno if isinstance(exc.lineno, int) and exc.lineno > 0 else None
        column = exc.offset if isinstance(exc.offset, int) and exc.offset > 0 else None
        msg = exc.msg or "invalid syntax"
        raw = [f'File "{filename}", line {line if line is not None else "?"}']
        if exc.text:
            snippet = exc.text.rstrip("\n")
            raw.append(f"    {snippet.strip()}")
            if column is not None:
                indent = len(snippet) - len(snippet.lstrip())
                raw.append("    " + " " * max(column - 1 - indent, 0) + "^")
        raw.append(f"{name}: {msg}")
        message = sanitize_error_text("\n".join(raw), max_chars=max_chars, redact_paths=redact_paths)
        return RepairError(
            kind="syntax",
            language="python",
            code=name,
            summary=_clean_summary(
                sanitize_error_text(f"{name}: {msg}", max_chars=max_chars, redact_paths=redact_paths),
                max_chars,
            ),
            message=message,
            file=_clean_file(filename, redact_paths, max_chars),
            line=line,
            column=column,
        )
    except ValueError as exc:  # e.g. source containing NUL bytes
        message = sanitize_error_text(
            f"ValueError: {exc}", max_chars=max_chars, redact_paths=redact_paths
        )
        return RepairError(
            kind="syntax",
            language="python",
            code="ValueError",
            summary=_clean_summary(message, max_chars),
            message=message,
            file=_clean_file(filename, redact_paths, max_chars),
        )
    return None


def _first_compile_location(
    language: str, text: str
) -> tuple[str | None, str | None, int | None, int | None, str | None]:
    """Return ``(code, file, line, column, msg)`` for the first diagnostic."""
    if language == "c":
        match = _GCC_CLANG.search(text)
        if match:
            col = match.group("col")
            return (
                "c_compile_error",
                match.group("file"),
                int(match.group("line")),
                int(col) if col else None,
                match.group("msg"),
            )
    elif language == "rust":
        match = _RUSTC_ERROR.search(text)
        if match:
            location = _RUSTC_LOCATION.search(text, match.end())
            code = match.group("code") or "rust_compile_error"
            if location:
                return (
                    code,
                    location.group("file"),
                    int(location.group("line")),
                    int(location.group("col")),
                    match.group("msg"),
                )
            return code, None, None, None, match.group("msg")
    elif language == "verilog":
        for pattern, code in ((_VERILATOR, "verilator_error"), (_IVERILOG, "iverilog_error")):
            match = pattern.search(text)
            if match:
                col = match.groupdict().get("col")
                return (
                    code,
                    match.group("file"),
                    int(match.group("line")),
                    int(col) if col else None,
                    match.group("msg"),
                )
    return None, None, None, None, None


def classify_compile_failure(
    language: str,
    *,
    returncode: int | None,
    stderr: str | bytes = "",
    stdout: str | bytes = "",
    timed_out: bool = False,
    max_chars: int = DEFAULT_MAX_ERROR_CHARS,
    redact_paths: Sequence[str] = (),
) -> RepairError | None:
    """Return a compile error for a C, Rust or Verilog build, or ``None`` on success.

    The first ``file:line[:col]`` diagnostic of gcc/clang, rustc, Verilator or
    Icarus Verilog is parsed for the summary; the whole (sanitized) output is
    kept as ``message``. A timeout or a missing returncode is a failure.
    """
    if language not in _COMPILED_LANGUAGES:
        raise ValueError(f"compile language must be one of {sorted(_COMPILED_LANGUAGES)}")
    if returncode == 0 and not timed_out:
        return None
    pieces = []
    for stream in (stderr, stdout):
        text = sanitize_error_text(stream, max_chars=max_chars * 4, redact_paths=redact_paths)
        if text:
            pieces.append(text)
    combined = "\n".join(pieces)
    if timed_out:
        combined = (combined + "\n" if combined else "") + "compiler timed out"
    code, file, line, column, msg = _first_compile_location(language, combined)
    if code is None:
        code = "compile_timeout" if timed_out else f"{language}_compile_failed"
        status = "timed out" if timed_out else f"exited with status {returncode}"
        first = next((ln for ln in combined.split("\n") if ln.strip()), "")
        msg = f"compiler {status}" + (f": {first.strip()}" if first else "")
    message = _trim_middle(combined or f"compiler exited with status {returncode}", max_chars)
    return RepairError(
        kind="compile",
        language=language,  # type: ignore[arg-type]
        code=code,
        summary=_clean_summary(msg or code, max_chars),
        message=message,
        file=_clean_file(file, redact_paths, max_chars),
        line=line,
        column=column,
    )


# --------------------------------------------------------------------------
# Repair prompt
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RepairPrompt:
    text: str
    sha256: str
    attempt: int
    mode: RepairMode


def _normalize_code(text: str, max_chars: int) -> str:
    return _trim_middle(text.replace("\r\n", "\n").replace("\r", "\n"), max_chars)


def build_repair_prompt(
    *,
    parent_code: str,
    failed_child: str,
    error: RepairError,
    attempt: int,
    max_attempts: int,
    mode: RepairMode = "full_rewrite",
    failed_edit: str | None = None,
    task_summary: str | None = None,
    max_code_chars: int = DEFAULT_MAX_CODE_CHARS,
) -> RepairPrompt:
    """Build a deterministic repair prompt from parent, failed child and error.

    ``failed_child`` is the broken program to fix. ``failed_edit`` is the
    SEARCH/REPLACE text that failed to apply, shown for diff-apply errors.
    In ``"diff"`` mode the model must answer with SEARCH/REPLACE blocks that
    apply to the failed child; in ``"full_rewrite"`` mode with the complete
    program in one fenced code block.
    """
    if mode not in ("diff", "full_rewrite"):
        raise ValueError("mode must be 'diff' or 'full_rewrite'")
    if not isinstance(error, RepairError):
        raise TypeError("error must be a RepairError")
    _require_int(max_attempts, "max_attempts", minimum=1, maximum=MAX_REPAIR_ATTEMPTS_LIMIT)
    _require_int(attempt, "attempt", minimum=1, maximum=max_attempts)
    _require_int(max_code_chars, "max_code_chars", minimum=_MIN_TRIM_CHARS)
    fence = error.language if error.language in ("python", "c", "rust", "verilog") else ""
    if error.kind == "diff_apply":
        fence = ""
    sections = [
        f"## Repair request (attempt {attempt} of {max_attempts})",
        "",
        "Your previous proposal could not be evaluated because it failed a "
        f"{error.kind.replace('_', '-')} check. Fix only what the error requires: "
        "keep the intended improvement and change nothing unrelated.",
    ]
    if task_summary:
        sections += ["", "### Task", _normalize_code(task_summary, 4_000)]
    sections += [
        "",
        f"### Error ({error.code} at {error.location()})",
        "```text",
        error.message,
        "```",
        "",
        "### Original parent program (last valid version)",
        f"```{fence}",
        _normalize_code(parent_code, max_code_chars),
        "```",
    ]
    if failed_edit:
        sections += [
            "",
            "### Proposed edit that failed to apply",
            "```text",
            _normalize_code(failed_edit, max_code_chars),
            "```",
        ]
    child_title = (
        "### Current program (the edit was not applied)"
        if error.kind == "diff_apply"
        else "### Failed child program (to repair)"
    )
    sections += ["", child_title, f"```{fence}", _normalize_code(failed_child, max_code_chars), "```", ""]
    if mode == "diff":
        sections.append(
            "Answer with SEARCH/REPLACE blocks that apply to the program shown "
            "above under the current/failed program heading, in the form:\n"
            "<<<<<<< SEARCH\n<exact lines to replace>\n=======\n<new lines>\n"
            ">>>>>>> REPLACE"
        )
    else:
        sections.append(
            "Answer with the complete corrected program in a single fenced code "
            "block and nothing else."
        )
    text = "\n".join(sections) + "\n"
    return RepairPrompt(
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        attempt=attempt,
        mode=mode,
    )


# --------------------------------------------------------------------------
# Validators
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RepairValidation:
    """Result of validating one repair reply.

    ``candidate`` is the program text the reply produced when it could be
    built (also for a reply that applied but still fails). ``error`` is
    ``None`` exactly when the repair is valid.
    """

    candidate: str | None
    error: RepairError | None

    def __post_init__(self) -> None:
        if self.error is None and self.candidate is None:
            raise ValueError("a valid repair must carry its candidate text")

    @property
    def ok(self) -> bool:
        return self.error is None


class RepairValidator(Protocol):
    def __call__(self, reply: str, edit_target: str) -> RepairValidation: ...


def extract_repaired_source(reply: str) -> str:
    """Return the program from a full-rewrite reply.

    The first fenced code block wins; a reply without a fence is used as is.
    Line endings are normalized to ``\\n``.
    """
    text = reply.replace("\r\n", "\n").replace("\r", "\n")
    match = _FENCED_BLOCK.search(text)
    body = match.group(1) if match else text
    return body if body.endswith("\n") else body + "\n"


def _apply_reply(
    reply: str,
    edit_target: str,
    *,
    mode: RepairMode,
    fuzzy: FuzzyMatchPolicy | None,
    editable_regions: list[tuple[int, int]] | None,
    max_chars: int,
    redact_paths: Sequence[str],
) -> tuple[str | None, RepairError | None]:
    if mode == "full_rewrite":
        return extract_repaired_source(reply), None
    target = edit_target.replace("\r\n", "\n").replace("\r", "\n")
    edit = reply.replace("\r\n", "\n").replace("\r", "\n")
    applied = apply_diff_detailed(target, edit, fuzzy=fuzzy, editable_regions=editable_regions)
    if applied.error is not None:
        return None, classify_diff_apply_failure(
            applied.error, max_chars=max_chars, redact_paths=redact_paths
        )
    return applied.code, None


def make_python_syntax_validator(
    *,
    mode: RepairMode = "full_rewrite",
    filename: str = "program.py",
    fuzzy: FuzzyMatchPolicy | None = None,
    editable_regions: list[tuple[int, int]] | None = None,
    max_chars: int = DEFAULT_MAX_ERROR_CHARS,
    redact_paths: Sequence[str] = (),
) -> RepairValidator:
    """Validator that applies the reply and checks Python syntax with ``ast``."""

    def validate(reply: str, edit_target: str) -> RepairValidation:
        candidate, error = _apply_reply(
            reply,
            edit_target,
            mode=mode,
            fuzzy=fuzzy,
            editable_regions=editable_regions,
            max_chars=max_chars,
            redact_paths=redact_paths,
        )
        if error is not None:
            return RepairValidation(None, error)
        assert candidate is not None
        syntax = classify_python_syntax(
            candidate, filename=filename, max_chars=max_chars, redact_paths=redact_paths
        )
        return RepairValidation(candidate, syntax)

    return validate


@dataclass(frozen=True)
class CompileResult:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


CompileRunner = Callable[[str], CompileResult]


@dataclass(frozen=True)
class SubprocessCompileRunner:
    """Compile source with a local toolchain in a fresh temporary directory.

    ``argv`` is the compiler command; the source file path is appended. The
    temporary directory is removed afterwards and its path is redacted from
    the output. This runs a local process with host access and is not a
    sandbox; pass only toolchains you trust.
    """

    argv: tuple[str, ...]
    filename: str = "candidate.c"
    timeout_sec: float = 30.0

    def __post_init__(self) -> None:
        if not self.argv or not all(isinstance(a, str) and a for a in self.argv):
            raise ValueError("argv must be a non-empty tuple of non-empty strings")
        if os.path.basename(self.filename) != self.filename or not self.filename:
            raise ValueError("filename must be a bare file name")
        _optional_limit(self.timeout_sec, "timeout_sec", number=True)

    def __call__(self, source: str) -> CompileResult:
        with tempfile.TemporaryDirectory(prefix="le-repair-") as tmp:
            path = os.path.join(tmp, self.filename)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(source.replace("\r\n", "\n"))
            try:
                proc = subprocess.run(
                    [*self.argv, self.filename],
                    cwd=tmp,
                    capture_output=True,
                    timeout=self.timeout_sec,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired as exc:
                return CompileResult(
                    None,
                    self._clean(exc.stdout, tmp),
                    self._clean(exc.stderr, tmp),
                    timed_out=True,
                )
            return CompileResult(
                proc.returncode, self._clean(proc.stdout, tmp), self._clean(proc.stderr, tmp)
            )

    @staticmethod
    def _clean(data: bytes | str | None, tmp: str) -> str:
        if data is None:
            return ""
        text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
        for variant in _path_variants(tmp):
            text = text.replace(variant + os.sep, "").replace(variant + "/", "")
            text = text.replace(variant, ".")
        return text


def make_compile_validator(
    runner: CompileRunner,
    *,
    language: Literal["c", "rust", "verilog"],
    mode: RepairMode = "full_rewrite",
    fuzzy: FuzzyMatchPolicy | None = None,
    editable_regions: list[tuple[int, int]] | None = None,
    max_chars: int = DEFAULT_MAX_ERROR_CHARS,
    redact_paths: Sequence[str] = (),
) -> RepairValidator:
    """Validator that applies the reply and compiles it with ``runner``."""
    if language not in _COMPILED_LANGUAGES:
        raise ValueError(f"language must be one of {sorted(_COMPILED_LANGUAGES)}")

    def validate(reply: str, edit_target: str) -> RepairValidation:
        candidate, error = _apply_reply(
            reply,
            edit_target,
            mode=mode,
            fuzzy=fuzzy,
            editable_regions=editable_regions,
            max_chars=max_chars,
            redact_paths=redact_paths,
        )
        if error is not None:
            return RepairValidation(None, error)
        assert candidate is not None
        result = runner(candidate)
        if not isinstance(result, CompileResult):
            raise TypeError("compile runner must return a CompileResult")
        failure = classify_compile_failure(
            language,
            returncode=result.returncode,
            stderr=result.stderr,
            stdout=result.stdout,
            timed_out=result.timed_out,
            max_chars=max_chars,
            redact_paths=redact_paths,
        )
        return RepairValidation(candidate, failure)

    return validate


# --------------------------------------------------------------------------
# Repair loop
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RepairLLMReply:
    """One repair-role completion and its usage. ``cost_microusd`` may be unknown."""

    text: str
    tokens: int = 0
    cost_microusd: int | None = None
    seconds: float = 0.0
    provider_attempts: int = 1

    def usage(self) -> RepairUsage:
        return RepairUsage(
            calls=1,
            provider_attempts=self.provider_attempts,
            tokens=self.tokens,
            cost_microusd=self.cost_microusd,
            seconds=self.seconds,
        )


RepairLLM = Callable[[str, str], "RepairLLMReply | str"]
"""``call_llm(prompt_text, role)``; ``role`` is always :data:`REPAIR_ROLE`."""

BudgetGuard = Callable[[], "str | None"]
"""Return a refusal reason to stop before the next repair call, else ``None``."""


def run_budget_guard(budget: object, *, role: str = REPAIR_ROLE) -> BudgetGuard:
    """Wrap ``RunBudget.check_before_llm_call(role=...)`` as a :data:`BudgetGuard`."""
    check = getattr(budget, "check_before_llm_call", None)
    if not callable(check):
        raise TypeError("budget must provide check_before_llm_call(role=...)")

    def guard() -> str | None:
        return check(role=role)

    return guard


@dataclass(frozen=True)
class RepairAttempt:
    attempt: int
    status: AttemptStatus
    prompt_sha256: str
    reply_sha256: str
    usage: RepairUsage
    error: RepairError | None

    def to_record(self) -> dict:
        return {
            "attempt": self.attempt,
            "status": self.status,
            "prompt_sha256": self.prompt_sha256,
            "reply_sha256": self.reply_sha256,
            "usage": self.usage.to_record(),
            "error": None if self.error is None else self.error.to_record(),
        }


@dataclass(frozen=True)
class SelfRepairOutcome:
    """Result of :func:`run_self_repair`.

    ``repaired_code`` is set only when ``status == "repaired"``.
    ``final_error`` is the last error seen (``None`` after a repair).
    ``usage`` is attributed to the ``repair`` role only.
    """

    status: OutcomeStatus
    max_repair_attempts: int
    initial_error: RepairError
    final_error: RepairError | None
    attempts: tuple[RepairAttempt, ...] = field(default_factory=tuple)
    repaired_code: str | None = None
    usage: RepairUsage = field(default_factory=RepairUsage)
    stop_reason: str | None = None

    @property
    def repaired(self) -> bool:
        return self.status == "repaired"

    def to_record(self) -> dict:
        return {
            "schema": SELF_REPAIR_SCHEMA,
            "role": REPAIR_ROLE,
            "status": self.status,
            "max_repair_attempts": self.max_repair_attempts,
            "attempts_used": len(self.attempts),
            "stop_reason": self.stop_reason,
            "initial_error": self.initial_error.to_record(),
            "final_error": None if self.final_error is None else self.final_error.to_record(),
            "repaired_code_sha256": (
                None
                if self.repaired_code is None
                else hashlib.sha256(self.repaired_code.encode("utf-8")).hexdigest()
            ),
            "attempts": [attempt.to_record() for attempt in self.attempts],
            "usage": self.usage.to_record(),
        }


def _coerce_reply(raw: object) -> RepairLLMReply:
    if isinstance(raw, RepairLLMReply):
        return raw
    if isinstance(raw, str):
        return RepairLLMReply(text=raw)
    raise TypeError("call_llm must return a RepairLLMReply or str")


def run_self_repair(
    *,
    config: SelfRepairConfig,
    parent_code: str,
    failed_child: str,
    error: RepairError,
    call_llm: RepairLLM,
    validator: RepairValidator,
    budget_guard: BudgetGuard | None = None,
    mode: RepairMode = "full_rewrite",
    failed_edit: str | None = None,
    task_summary: str | None = None,
    spent_before: RepairUsage | None = None,
) -> SelfRepairOutcome:
    """Run up to ``config.max_repair_attempts`` repair turns.

    Before every call, ``budget_guard`` (for example :func:`run_budget_guard`)
    and ``config.repair_role_budget`` may refuse; a refusal stops the loop
    with ``status="budget_refused"``. Each reply is checked with
    ``validator(reply_text, edit_target)``; the first valid one ends the loop
    with ``status="repaired"``. A reply that builds a program but still fails
    becomes the failed child for the next attempt, and its error is fed back.
    Exceptions from ``call_llm``, the guard or the validator (including
    cancellation) propagate unchanged.
    """
    if not isinstance(config, SelfRepairConfig):
        raise TypeError("config must be a SelfRepairConfig")
    if not isinstance(error, RepairError):
        raise TypeError("error must be a RepairError")
    if not isinstance(parent_code, str) or not isinstance(failed_child, str):
        raise TypeError("parent_code and failed_child must be str")
    limit = config.max_repair_attempts
    if limit == 0:
        return SelfRepairOutcome(
            status="disabled",
            max_repair_attempts=0,
            initial_error=error,
            final_error=error,
            stop_reason="repair_disabled",
        )
    prior = spent_before if spent_before is not None else RepairUsage()
    usage = RepairUsage()
    attempts: list[RepairAttempt] = []
    current_error = error
    edit_target = failed_child
    current_edit = failed_edit
    for number in range(1, limit + 1):
        refusal = budget_guard() if budget_guard is not None else None
        if refusal is None and config.repair_role_budget is not None:
            refusal = config.repair_role_budget.refusal(prior.plus(usage))
        if refusal is not None:
            return SelfRepairOutcome(
                status="budget_refused",
                max_repair_attempts=limit,
                initial_error=error,
                final_error=current_error,
                attempts=tuple(attempts),
                usage=usage,
                stop_reason=str(refusal),
            )
        prompt = build_repair_prompt(
            parent_code=parent_code,
            failed_child=edit_target,
            error=current_error,
            attempt=number,
            max_attempts=limit,
            mode=mode,
            failed_edit=current_edit if current_error.kind == "diff_apply" else None,
            task_summary=task_summary,
            max_code_chars=config.max_code_chars,
        )
        reply = _coerce_reply(call_llm(prompt.text, REPAIR_ROLE))
        call_usage = reply.usage()
        usage = usage.plus(call_usage)
        validation = validator(reply.text, edit_target)
        if not isinstance(validation, RepairValidation):
            raise TypeError("validator must return a RepairValidation")
        reply_sha = hashlib.sha256(reply.text.encode("utf-8")).hexdigest()
        if validation.ok:
            attempts.append(
                RepairAttempt(number, "repaired", prompt.sha256, reply_sha, call_usage, None)
            )
            return SelfRepairOutcome(
                status="repaired",
                max_repair_attempts=limit,
                initial_error=error,
                final_error=None,
                attempts=tuple(attempts),
                repaired_code=validation.candidate,
                usage=usage,
                stop_reason="repaired",
            )
        assert validation.error is not None
        current_error = validation.error
        attempts.append(
            RepairAttempt(number, "failed", prompt.sha256, reply_sha, call_usage, current_error)
        )
        if validation.candidate is not None:
            edit_target = validation.candidate
            current_edit = None
        else:
            current_edit = reply.text
    return SelfRepairOutcome(
        status="exhausted",
        max_repair_attempts=limit,
        initial_error=error,
        final_error=current_error,
        attempts=tuple(attempts),
        usage=usage,
        stop_reason="max_repair_attempts_exhausted",
    )
