"""Offline Rust candidate build-and-benchmark runner (arXiv:2506.13131 §2.1, Table 1).

AlphaEvolve evolves whole programs in several languages and scores them with
an automated evaluator.  This module builds and times one Rust candidate
workspace on the local host:

``rustc`` mode
    ``rustc --error-format=json`` compiles one source file to a binary, which
    is then run ``benchmark_repeats`` times.  The score is
    ``1e9 / median_ns`` (runs per second), from integer wall-clock
    nanoseconds that include process start-up.
``cargo_test`` mode
    ``cargo test --offline --no-run --message-format=json`` builds, then
    ``cargo test --offline`` runs the tests.  The score is the libtest pass
    ratio.
``cargo_bench`` mode
    ``cargo bench --offline --no-run --message-format=json`` builds, then
    ``cargo bench --offline`` runs.  Libtest ``ns/iter`` lines are parsed as
    integer nanoseconds and the score is ``1e9 / total_ns``.

Every cargo command carries ``--offline`` and runs with
``CARGO_NET_OFFLINE=true``.  ``rustc`` itself has no network access path.
Each run gets a private scratch directory holding a copy of the workspace
(regular files only, links skipped), an isolated ``CARGO_TARGET_DIR``, an
isolated ``HOME`` and, by default, an isolated empty ``CARGO_HOME``.  The child
environment is built from scratch: only ``PATH`` and the few platform variables
a host linker needs are forwarded, never provider keys.

Compiler and Clippy diagnostics from ``--message-format=json`` are reduced to
short, redacted prompt feedback: level, code, message and primary span
``file:line:col`` for the first few items, plus a total count.

Honesty boundaries:

* This is a **local subprocess**, not a security sandbox.  A candidate
  ``build.rs`` or proc macro runs arbitrary code with the user's privileges.
* ``shared_cache`` points ``CARGO_HOME`` at an existing cache, which cargo
  only reads in offline mode for already-vendored crates.  This runner does
  not write-protect that directory.
* An optional ``external_command_policy`` mapping is checked with
  :func:`~libreevolve.core.candidate_runner.authorize_host_command` before each
  launch (deny, basename allowlist, resolved-path allowlist).  Its resource
  limits are not enforced here.
* When ``run_cpu_time_sec`` is set, the candidate run (not the build) is
  wrapped on POSIX with
  :func:`~libreevolve.core.compute_budget.posix_rlimit_launch_args`, which sets
  ``RLIMIT_CPU`` and ``RLIMIT_CORE=0`` (#645/#811).  It is unset by default,
  and Windows has no such limit here.  Timeouts always kill the owned process
  tree through the injected process runner.
* Timing is wall clock on a shared host.  It is noisy evidence about one
  machine at one time, not a portable benchmark.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import enum
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import statistics
import sys
import tempfile
import time
from typing import TYPE_CHECKING

from libreevolve.core.candidate_runner import (
    HostProcessRunner,
    ProcessOutcome,
    authorize_host_command,
    run_owned_host_process,
)
from libreevolve.core.compute_budget import posix_rlimit_launch_args
from libreevolve.core.path_utils import is_path_link
from libreevolve.core.redaction import redact_sensitive_text

if TYPE_CHECKING:  # pragma: no cover - typing only
    from libreevolve.core.evaluator import EvaluationStageResult

RUST_RUNNER_SCHEMA = "libreevolve.rust_runner_result.v1"
RUST_LANGUAGE = "rust"

MODE_RUSTC = "rustc"
MODE_CARGO_TEST = "cargo_test"
MODE_CARGO_BENCH = "cargo_bench"
RUST_MODES = (MODE_RUSTC, MODE_CARGO_TEST, MODE_CARGO_BENCH)

CARGO_HOME_ISOLATED = "isolated"
CARGO_HOME_SHARED_CACHE = "shared_cache"
CARGO_HOME_MODES = (CARGO_HOME_ISOLATED, CARGO_HOME_SHARED_CACHE)

RUST_EDITIONS = ("2015", "2018", "2021", "2024")
RUST_OPT_LEVELS = ("0", "1", "2", "3", "s", "z")

MAX_BENCHMARK_REPEATS = 101
MAX_DIAGNOSTIC_ITEMS = 64
MAX_TIMEOUT_SEC = 86_400.0
DEFAULT_OUTPUT_MAX_CHARS = 20_000
_NS_PER_SEC = 1_000_000_000

# Variables forwarded from the host when present.  ``PATH`` lets rustc find the
# system linker; the Windows names let the MSVC linker and temp files resolve.
# ``RUSTUP_TOOLCHAIN`` pins a rustup proxy to one installed toolchain.
_POSIX_PASSTHROUGH = ("PATH", "TMPDIR", "RUSTUP_TOOLCHAIN")
_WINDOWS_PASSTHROUGH = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "RUSTUP_TOOLCHAIN",
)

_SKIPPED_MESSAGE_RE = re.compile(
    r"^(?:aborting due to|could not compile|\d+ warnings? emitted|"
    r"build failed|warning: build failed)",
    re.IGNORECASE,
)
_TEST_RESULT_RE = re.compile(
    r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed(?:; (\d+) ignored)?"
)
_BENCH_RE = re.compile(r"^test (\S+) +\.\.\. +bench: +([\d,]+(?:\.\d+)?) ns/iter")
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}$")


class RustRunnerConfigError(ValueError):
    """Raised when :class:`RustRunnerOptions` are invalid."""


class RustRunStatus(str, enum.Enum):
    """Typed outcome of one Rust candidate run."""

    OK = "ok"
    BUILD_FAILED = "build_failed"
    TEST_FAILED = "test_failed"
    RUN_FAILED = "run_failed"
    BUILD_TIMEOUT = "build_timeout"
    RUN_TIMEOUT = "run_timeout"
    TOOLCHAIN_UNAVAILABLE = "toolchain_unavailable"
    COMMAND_BLOCKED = "command_blocked"
    SPAWN_ERROR = "spawn_error"


# Mapping onto the existing ``candidate_runner`` failure reasons, so a Rust
# stage reports the same ``error`` strings the evaluator already understands.
FAILURE_REASON_BY_STATUS: dict[RustRunStatus, str | None] = {
    RustRunStatus.OK: None,
    RustRunStatus.BUILD_FAILED: "candidate_runner_build_failed",
    RustRunStatus.TEST_FAILED: "candidate_runner_run_failed",
    RustRunStatus.RUN_FAILED: "candidate_runner_run_failed",
    RustRunStatus.BUILD_TIMEOUT: "candidate_build_timeout",
    RustRunStatus.RUN_TIMEOUT: "candidate_runner_timeout",
    RustRunStatus.TOOLCHAIN_UNAVAILABLE: "candidate_runner_toolchain_unavailable",
    RustRunStatus.COMMAND_BLOCKED: "candidate_runner_command_blocked",
    RustRunStatus.SPAWN_ERROR: "candidate_runner_spawn_error",
}


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


def _positive_timeout(label: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RustRunnerConfigError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or number <= 0 or number > MAX_TIMEOUT_SEC:
        raise RustRunnerConfigError(f"{label} must be in (0, {MAX_TIMEOUT_SEC:g}]")
    return number


def _bounded_int(label: str, value: object, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RustRunnerConfigError(f"{label} must be an integer")
    if value < minimum or value > maximum:
        raise RustRunnerConfigError(f"{label} must be in [{minimum}, {maximum}]")
    return value


def _safe_relative_path(label: str, value: object) -> str:
    if not isinstance(value, str) or not _SAFE_PATH_RE.fullmatch(value):
        raise RustRunnerConfigError(f"{label} must be a relative POSIX path")
    parts = PurePosixPath(value).parts
    if any(part in ("..", ".") for part in parts):
        raise RustRunnerConfigError(f"{label} must not contain '.' or '..'")
    return value


@dataclass(frozen=True)
class RustRunnerOptions:
    """Runner-local options.

    These live here, not in ``Config``: plumbing them through ``Config`` and
    problem YAML is a follow-up.
    """

    mode: str = MODE_RUSTC
    source_file: str = "main.rs"
    manifest_file: str = "Cargo.toml"
    edition: str = "2021"
    opt_level: str = "3"
    release: bool = True
    build_timeout_sec: float = 120.0
    run_timeout_sec: float = 30.0
    benchmark_repeats: int = 5
    run_args: tuple[str, ...] = ()
    clippy: bool = False
    cargo_home_mode: str = CARGO_HOME_ISOLATED
    shared_cargo_home: str | None = None
    rustc_executable: str = "rustc"
    cargo_executable: str = "cargo"
    extra_env_passthrough: tuple[str, ...] = ()
    run_cpu_time_sec: float | None = None
    max_diagnostics: int = 8
    max_message_chars: int = 300
    max_feedback_chars: int = 4000
    output_max_chars: int = DEFAULT_OUTPUT_MAX_CHARS
    keep_scratch: bool = False

    def __post_init__(self) -> None:
        if self.mode not in RUST_MODES:
            raise RustRunnerConfigError(f"mode must be one of {list(RUST_MODES)}")
        _safe_relative_path("source_file", self.source_file)
        _safe_relative_path("manifest_file", self.manifest_file)
        if self.edition not in RUST_EDITIONS:
            raise RustRunnerConfigError(f"edition must be one of {list(RUST_EDITIONS)}")
        if self.opt_level not in RUST_OPT_LEVELS:
            raise RustRunnerConfigError(f"opt_level must be one of {list(RUST_OPT_LEVELS)}")
        if not isinstance(self.release, bool) or not isinstance(self.clippy, bool):
            raise RustRunnerConfigError("release and clippy must be booleans")
        if not isinstance(self.keep_scratch, bool):
            raise RustRunnerConfigError("keep_scratch must be a boolean")
        object.__setattr__(
            self, "build_timeout_sec", _positive_timeout("build_timeout_sec", self.build_timeout_sec)
        )
        object.__setattr__(
            self, "run_timeout_sec", _positive_timeout("run_timeout_sec", self.run_timeout_sec)
        )
        if self.run_cpu_time_sec is not None:
            object.__setattr__(
                self,
                "run_cpu_time_sec",
                _positive_timeout("run_cpu_time_sec", self.run_cpu_time_sec),
            )
        _bounded_int("benchmark_repeats", self.benchmark_repeats, 1, MAX_BENCHMARK_REPEATS)
        _bounded_int("max_diagnostics", self.max_diagnostics, 0, MAX_DIAGNOSTIC_ITEMS)
        _bounded_int("max_message_chars", self.max_message_chars, 16, 10_000)
        _bounded_int("max_feedback_chars", self.max_feedback_chars, 64, 100_000)
        _bounded_int("output_max_chars", self.output_max_chars, 0, 1_000_000)
        args = tuple(self.run_args)
        if not all(isinstance(arg, str) and "\x00" not in arg for arg in args):
            raise RustRunnerConfigError("run_args must be strings without NUL")
        object.__setattr__(self, "run_args", args)
        passthrough = tuple(self.extra_env_passthrough)
        if not all(isinstance(n, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_()]*", n) for n in passthrough):
            raise RustRunnerConfigError("extra_env_passthrough must be variable names")
        object.__setattr__(self, "extra_env_passthrough", passthrough)
        for label in ("rustc_executable", "cargo_executable"):
            value = getattr(self, label)
            if not isinstance(value, str) or not value or "\x00" in value:
                raise RustRunnerConfigError(f"{label} must be a non-empty string")
        if self.cargo_home_mode not in CARGO_HOME_MODES:
            raise RustRunnerConfigError(f"cargo_home_mode must be one of {list(CARGO_HOME_MODES)}")
        if self.cargo_home_mode == CARGO_HOME_SHARED_CACHE:
            if not isinstance(self.shared_cargo_home, str) or not os.path.isabs(self.shared_cargo_home):
                raise RustRunnerConfigError(
                    "shared_cache cargo_home_mode needs an absolute shared_cargo_home"
                )
        elif self.shared_cargo_home is not None:
            raise RustRunnerConfigError("shared_cargo_home is only valid with shared_cache")

    @property
    def uses_cargo(self) -> bool:
        return self.mode != MODE_RUSTC


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RustDiagnostic:
    """One compiler or Clippy diagnostic reduced to prompt-safe fields."""

    level: str
    message: str
    code: str | None = None
    file: str | None = None
    line: int | None = None
    column: int | None = None

    @property
    def location(self) -> str | None:
        if self.file is None:
            return None
        if self.line is None:
            return self.file
        if self.column is None:
            return f"{self.file}:{self.line}"
        return f"{self.file}:{self.line}:{self.column}"

    def to_dict(self) -> dict[str, object]:
        return {
            "level": self.level,
            "code": self.code,
            "message": self.message,
            "file": self.file,
            "line": self.line,
            "column": self.column,
        }

    def render(self) -> str:
        head = self.level if self.code is None else f"{self.level}[{self.code}]"
        location = self.location
        return f"{head} {location}: {self.message}" if location else f"{head}: {self.message}"


@dataclass(frozen=True)
class RustDiagnostics:
    """All parsed diagnostics, deduplicated, errors before warnings."""

    items: tuple[RustDiagnostic, ...] = ()

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def error_count(self) -> int:
        return sum(1 for item in self.items if item.level in ("error", "error: internal compiler error"))

    @property
    def warning_count(self) -> int:
        return sum(1 for item in self.items if item.level == "warning")

    def merged(self, other: "RustDiagnostics") -> "RustDiagnostics":
        return RustDiagnostics(_order_and_dedupe([*self.items, *other.items]))


def _to_text(data: bytes | str) -> str:
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    else:
        text = data
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _clean_message(text: str, limit: int, scrub: Callable[[str], str]) -> str:
    first = text.strip().split("\n", 1)[0].strip()
    first = scrub(redact_sensitive_text(first))
    first = "".join(ch if ch.isprintable() else "?" for ch in first)
    if len(first) > limit:
        first = first[: max(0, limit - 3)].rstrip() + "..."
    return first


def _display_path(file_name: str, roots: Sequence[str]) -> str:
    normalized = file_name.replace("\\", "/")
    for root in roots:
        prefix = root.replace("\\", "/").rstrip("/") + "/"
        if root and normalized.startswith(prefix):
            return normalized[len(prefix):]
    if normalized.startswith("/") or PureWindowsPath(file_name).drive:
        # Never surface host paths outside the candidate workspace.
        return "<external>/" + PurePosixPath(normalized).name
    return normalized


def _diagnostic_from_message(
    message: Mapping[str, object],
    *,
    roots: Sequence[str],
    max_message_chars: int,
    scrub: Callable[[str], str],
) -> RustDiagnostic | None:
    level = message.get("level")
    text = message.get("message")
    if not isinstance(level, str) or not isinstance(text, str):
        return None
    if level not in ("error", "warning", "error: internal compiler error"):
        return None
    spans_value = message.get("spans")
    spans = [s for s in spans_value if isinstance(s, Mapping)] if isinstance(spans_value, list) else []
    if not spans and _SKIPPED_MESSAGE_RE.match(text.strip()):
        return None
    code_value = message.get("code")
    code = None
    if isinstance(code_value, Mapping) and isinstance(code_value.get("code"), str):
        code = _clean_message(str(code_value["code"]), 64, scrub)
    primary = next((s for s in spans if s.get("is_primary") is True), spans[0] if spans else None)
    file = line = column = None
    if primary is not None:
        file_name = primary.get("file_name")
        if isinstance(file_name, str) and file_name:
            file = _clean_message(_display_path(file_name, roots), 256, scrub)
        line_start = primary.get("line_start")
        column_start = primary.get("column_start")
        if isinstance(line_start, int) and not isinstance(line_start, bool):
            line = line_start
        if isinstance(column_start, int) and not isinstance(column_start, bool):
            column = column_start
    return RustDiagnostic(
        level=level,
        message=_clean_message(text, max_message_chars, scrub),
        code=code,
        file=file,
        line=line,
        column=column,
    )


def _order_and_dedupe(items: Iterable[RustDiagnostic]) -> tuple[RustDiagnostic, ...]:
    seen: set[RustDiagnostic] = set()
    unique: list[RustDiagnostic] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    errors = [item for item in unique if item.level != "warning"]
    warnings = [item for item in unique if item.level == "warning"]
    return tuple(errors + warnings)


def parse_rust_diagnostics(
    data: bytes | str,
    *,
    roots: Sequence[str] = (),
    max_message_chars: int = 300,
    scrub: Callable[[str], str] = lambda text: text,
) -> RustDiagnostics:
    """Parse rustc ``--error-format=json`` or cargo ``--message-format=json`` lines.

    Accepts raw bytes (invalid UTF-8 is replaced), CRLF line endings and lines
    that are not JSON (human test output, cargo status lines), which are
    skipped.  Both bare rustc diagnostics and cargo ``compiler-message``
    wrappers (which also carry Clippy lints) are understood.
    """
    items: list[RustDiagnostic] = []
    for raw_line in _to_text(data).split("\n"):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(record, Mapping):
            continue
        message: object = record
        if record.get("reason") == "compiler-message":
            message = record.get("message")
        elif "reason" in record:
            continue
        if not isinstance(message, Mapping):
            continue
        diagnostic = _diagnostic_from_message(
            message, roots=roots, max_message_chars=max_message_chars, scrub=scrub
        )
        if diagnostic is not None:
            items.append(diagnostic)
    return RustDiagnostics(_order_and_dedupe(items))


def format_rust_feedback(
    diagnostics: RustDiagnostics,
    *,
    max_items: int = 8,
    max_chars: int = 4000,
    tool: str = "rustc",
) -> str:
    """Concise prompt feedback: a count header and the first ``max_items`` items."""
    if diagnostics.total == 0:
        return ""
    shown = diagnostics.items[:max_items]
    errors = diagnostics.error_count
    warnings = diagnostics.warning_count
    header = (
        f"{tool}: {errors} error{'s' if errors != 1 else ''}, "
        f"{warnings} warning{'s' if warnings != 1 else ''} "
        f"(showing {len(shown)} of {diagnostics.total})"
    )
    lines = [header]
    used = len(header)
    omitted = diagnostics.total - len(shown)
    # Keep room for the "... N more diagnostics omitted" trailer.
    budget = max_chars - 40
    for index, item in enumerate(shown):
        rendered = item.render()
        if used + 1 + len(rendered) > budget:
            omitted = diagnostics.total - index
            break
        lines.append(rendered)
        used += 1 + len(rendered)
    if omitted > 0:
        lines.append(f"... {omitted} more diagnostic{'s' if omitted != 1 else ''} omitted")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 3)] + "..."
    return text


# ---------------------------------------------------------------------------
# Test and benchmark output
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RustTestCounts:
    passed: int = 0
    failed: int = 0
    ignored: int = 0
    result_lines: int = 0

    @property
    def total(self) -> int:
        return self.passed + self.failed


def parse_test_counts(output: bytes | str) -> RustTestCounts:
    """Sum every libtest ``test result:`` line in ``output``."""
    passed = failed = ignored = lines = 0
    for match in _TEST_RESULT_RE.finditer(_to_text(output)):
        passed += int(match.group(1))
        failed += int(match.group(2))
        ignored += int(match.group(3) or 0)
        lines += 1
    return RustTestCounts(passed, failed, ignored, lines)


def parse_bench_ns(output: bytes | str) -> dict[str, int]:
    """Parse libtest ``bench: 1,234 ns/iter`` lines into integer nanoseconds."""
    results: dict[str, int] = {}
    for line in _to_text(output).split("\n"):
        match = _BENCH_RE.match(line.strip())
        if not match:
            continue
        try:
            value = Decimal(match.group(2).replace(",", ""))
        except InvalidOperation:
            continue
        results[match.group(1)] = int(value.to_integral_value())
    return results


@dataclass(frozen=True)
class RustTiming:
    """Integer-nanosecond timing samples and their median."""

    samples_ns: tuple[int, ...]
    source: str

    @property
    def median_ns(self) -> int:
        return int(statistics.median_low(self.samples_ns))

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "samples_ns": list(self.samples_ns),
            "median_ns": self.median_ns,
        }


def timing_score(median_ns: int) -> float:
    """Runs per second: higher is better and always positive."""
    return _NS_PER_SEC / max(1, int(median_ns))


# ---------------------------------------------------------------------------
# Command and environment construction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RustLayout:
    """Per-run scratch layout; every path is private to one candidate run."""

    scratch: Path
    workspace: Path
    target_dir: Path
    cargo_home: Path
    home: Path

    @classmethod
    def under(cls, scratch: Path, options: RustRunnerOptions) -> "RustLayout":
        cargo_home = (
            Path(options.shared_cargo_home)
            if options.cargo_home_mode == CARGO_HOME_SHARED_CACHE and options.shared_cargo_home
            else scratch / "cargo-home"
        )
        return cls(
            scratch=scratch,
            workspace=scratch / "workspace",
            target_dir=scratch / "target",
            cargo_home=cargo_home,
            home=scratch / "home",
        )


def _exe_name(stem: str, *, windows: bool) -> str:
    return f"{stem}.exe" if windows else stem


def build_rust_env(
    layout: RustLayout,
    options: RustRunnerOptions,
    *,
    host_env: Mapping[str, str] | None = None,
    windows: bool | None = None,
    home_dir: str | None = None,
) -> dict[str, str]:
    """Return a minimal, offline child environment built from scratch."""
    source = dict(os.environ if host_env is None else host_env)
    is_windows = (os.name == "nt") if windows is None else windows
    names = list(_WINDOWS_PASSTHROUGH if is_windows else _POSIX_PASSTHROUGH)
    names.extend(options.extra_env_passthrough)
    lookup = {key.upper(): key for key in source} if is_windows else {key: key for key in source}
    env: dict[str, str] = {}
    for name in names:
        key = lookup.get(name.upper() if is_windows else name)
        if key is not None:
            env[name] = source[key]
    # rustup proxies need RUSTUP_HOME; HOME itself points into the scratch dir.
    rustup_home = source.get("RUSTUP_HOME")
    if not rustup_home:
        base = home_dir if home_dir is not None else str(Path.home())
        candidate = os.path.join(base, ".rustup")
        rustup_home = candidate if os.path.isdir(candidate) else None
    if rustup_home:
        env["RUSTUP_HOME"] = rustup_home
    env.update(
        {
            "HOME": str(layout.home),
            "CARGO_HOME": str(layout.cargo_home),
            "CARGO_TARGET_DIR": str(layout.target_dir),
            "CARGO_NET_OFFLINE": "true",
            "CARGO_TERM_COLOR": "never",
            "CARGO_INCREMENTAL": "0",
            "RUSTUP_AUTO_INSTALL": "0",
            "RUST_BACKTRACE": "0",
            "LC_ALL": "C",
        }
    )
    if is_windows:
        env["USERPROFILE"] = str(layout.home)
    return env


def rustc_binary_path(layout: RustLayout, *, windows: bool | None = None) -> Path:
    is_windows = (os.name == "nt") if windows is None else windows
    return layout.target_dir / _exe_name("candidate", windows=is_windows)


def build_rustc_command(
    rustc: str,
    layout: RustLayout,
    options: RustRunnerOptions,
    *,
    windows: bool | None = None,
) -> list[str]:
    """``rustc`` compile command; cwd is the copied workspace."""
    return [
        rustc,
        "--edition",
        options.edition,
        "--crate-type",
        "bin",
        "--crate-name",
        "candidate",
        "-C",
        f"opt-level={options.opt_level}",
        "--error-format=json",
        "-o",
        str(rustc_binary_path(layout, windows=windows)),
        options.source_file,
    ]


def _cargo_subcommand(options: RustRunnerOptions) -> str:
    return "bench" if options.mode == MODE_CARGO_BENCH else "test"


def build_cargo_build_command(cargo: str, layout: RustLayout, options: RustRunnerOptions) -> list[str]:
    """``cargo test|bench --offline --no-run --message-format=json`` build step."""
    argv = [
        cargo,
        _cargo_subcommand(options),
        "--offline",
        "--no-run",
        "--message-format=json",
        "--manifest-path",
        str(layout.workspace / options.manifest_file),
        "--target-dir",
        str(layout.target_dir),
    ]
    if options.release and options.mode == MODE_CARGO_TEST:
        argv.append("--release")
    return argv


def build_cargo_run_command(cargo: str, layout: RustLayout, options: RustRunnerOptions) -> list[str]:
    """``cargo test|bench --offline`` run step (already built, so no rebuild)."""
    argv = [
        cargo,
        _cargo_subcommand(options),
        "--offline",
        "--manifest-path",
        str(layout.workspace / options.manifest_file),
        "--target-dir",
        str(layout.target_dir),
    ]
    if options.release and options.mode == MODE_CARGO_TEST:
        argv.append("--release")
    if options.run_args:
        argv.extend(["--", *options.run_args])
    return argv


def build_clippy_command(cargo: str, layout: RustLayout, options: RustRunnerOptions) -> list[str]:
    return [
        cargo,
        "clippy",
        "--offline",
        "--all-targets",
        "--message-format=json",
        "--manifest-path",
        str(layout.workspace / options.manifest_file),
        "--target-dir",
        str(layout.target_dir),
    ]


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class RustCommandRecord:
    """A launched command with host paths replaced by placeholders."""

    step: str
    argv: list[str]
    returncode: int | None
    timed_out: bool
    elapsed_ns: int

    def to_dict(self) -> dict[str, object]:
        return {
            "step": self.step,
            "argv": list(self.argv),
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "elapsed_ns": self.elapsed_ns,
        }


@dataclass
class RustRunResult:
    """Typed result of one Rust candidate build and run."""

    status: RustRunStatus
    mode: str
    score: float | None = None
    feedback: str = ""
    diagnostics: RustDiagnostics = field(default_factory=RustDiagnostics)
    timing: RustTiming | None = None
    tests: RustTestCounts | None = None
    benchmarks: dict[str, int] = field(default_factory=dict)
    commands: list[RustCommandRecord] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    detail: str | None = None
    clippy_available: bool | None = None
    elapsed_ns: int = 0

    @property
    def passed(self) -> bool:
        return self.status is RustRunStatus.OK

    @property
    def skipped(self) -> bool:
        """True when nothing ran because the toolchain is missing."""
        return self.status is RustRunStatus.TOOLCHAIN_UNAVAILABLE

    @property
    def failure_reason(self) -> str | None:
        return FAILURE_REASON_BY_STATUS[self.status]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": RUST_RUNNER_SCHEMA,
            "language": RUST_LANGUAGE,
            "mode": self.mode,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
            "skipped": self.skipped,
            "score": self.score,
            "detail": self.detail,
            "feedback": self.feedback,
            "diagnostic_total": self.diagnostics.total,
            "diagnostic_errors": self.diagnostics.error_count,
            "diagnostic_warnings": self.diagnostics.warning_count,
            "diagnostics": [item.to_dict() for item in self.diagnostics.items],
            "timing": None if self.timing is None else self.timing.to_dict(),
            "tests": None
            if self.tests is None
            else {
                "passed": self.tests.passed,
                "failed": self.tests.failed,
                "ignored": self.tests.ignored,
            },
            "benchmarks_ns": dict(sorted(self.benchmarks.items())),
            "clippy_available": self.clippy_available,
            "commands": [command.to_dict() for command in self.commands],
            "elapsed_ns": self.elapsed_ns,
        }

    def metrics(self) -> dict[str, int | float | bool]:
        metrics: dict[str, int | float | bool] = {
            "is_valid": self.passed,
            "rust_diagnostic_errors": self.diagnostics.error_count,
            "rust_diagnostic_warnings": self.diagnostics.warning_count,
        }
        if self.score is not None:
            metrics["rust_score"] = self.score
        if self.timing is not None:
            metrics["rust_median_ns"] = self.timing.median_ns
        if self.tests is not None:
            metrics["rust_tests_passed"] = self.tests.passed
            metrics["rust_tests_failed"] = self.tests.failed
        return metrics

    def to_stage_result(self, name: str = "rust") -> "EvaluationStageResult":
        """Map onto the evaluator's :class:`EvaluationStageResult`."""
        from libreevolve.core.evaluator import EvaluationStageResult

        return EvaluationStageResult(
            name=name,
            passed=self.passed,
            score=self.score if self.passed else None,
            metrics=self.metrics(),
            stdout=self.stdout,
            stderr=self.feedback or self.stderr,
            error=self.failure_reason,
            elapsed_sec=self.elapsed_ns / _NS_PER_SEC,
            metadata={"rust_runner": self.to_dict()},
        )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


Which = Callable[..., str | None]


def _copy_workspace(source: Path, destination: Path) -> None:
    """Copy regular files only; links are skipped so nothing outside leaks in."""
    destination.mkdir(parents=True, exist_ok=True)
    for current, dirnames, filenames in os.walk(source):
        current_path = Path(current)
        dirnames[:] = sorted(
            d for d in dirnames if not is_path_link(current_path / d) and d != "target"
        )
        relative = current_path.relative_to(source)
        (destination / relative).mkdir(parents=True, exist_ok=True)
        for name in sorted(filenames):
            path = current_path / name
            if is_path_link(path) or not path.is_file():
                continue
            shutil.copyfile(path, destination / relative / name)


class RustRunner:
    """Build and time one Rust candidate workspace offline.

    ``process_runner`` has the :data:`HostProcessRunner` signature used by
    ``candidate_runner`` (the evaluator's owned-process launcher fits), and
    ``which``/``clock_ns``/``host_env`` are injectable so tests never need a
    toolchain or a real clock.
    """

    language = RUST_LANGUAGE

    def __init__(
        self,
        options: RustRunnerOptions | None = None,
        *,
        process_runner: HostProcessRunner = run_owned_host_process,
        which: Which = shutil.which,
        clock_ns: Callable[[], int] = time.perf_counter_ns,
        host_env: Mapping[str, str] | None = None,
        external_command_policy: Mapping[str, object] | None = None,
        scratch_parent: Path | None = None,
        windows: bool | None = None,
        home_dir: str | None = None,
    ) -> None:
        self.options = options or RustRunnerOptions()
        self._process_runner = process_runner
        self._which = which
        self._clock_ns = clock_ns
        self._host_env = dict(os.environ if host_env is None else host_env)
        self._policy = external_command_policy
        self._scratch_parent = scratch_parent
        self._windows = (os.name == "nt") if windows is None else windows
        self._home_dir = home_dir

    # -- helpers -----------------------------------------------------------

    def resolve_toolchain(self, env: Mapping[str, str]) -> tuple[str | None, str | None, str]:
        """Return ``(rustc, cargo, missing)``; ``missing`` names what is absent."""
        path = env.get("PATH", "")
        rustc = self._which(self.options.rustc_executable, path=path)
        cargo = None
        if self.options.uses_cargo:
            cargo = self._which(self.options.cargo_executable, path=path)
        missing = []
        if rustc is None:
            missing.append(PurePosixPath(self.options.rustc_executable.replace("\\", "/")).name)
        if self.options.uses_cargo and cargo is None:
            missing.append(PurePosixPath(self.options.cargo_executable.replace("\\", "/")).name)
        return rustc, cargo, ",".join(missing)

    def _scrubber(self, layout: RustLayout) -> Callable[[str], str]:
        replacements = sorted(
            {
                str(layout.workspace): "{workspace}",
                str(layout.target_dir): "{target_dir}",
                str(layout.cargo_home): "{cargo_home}",
                str(layout.home): "{home}",
                str(layout.scratch): "{scratch}",
            }.items(),
            key=lambda item: len(item[0]),
            reverse=True,
        )

        def scrub(text: str) -> str:
            for raw, placeholder in replacements:
                if raw:
                    text = text.replace(raw, placeholder)
                    text = text.replace(raw.replace("\\", "/"), placeholder)
            return text

        return scrub

    def _record_argv(self, argv: Sequence[str], scrub: Callable[[str], str]) -> list[str]:
        if not argv:
            return []
        executable = PurePosixPath(str(argv[0]).replace("\\", "/")).name
        return [executable, *(scrub(str(arg)) for arg in argv[1:])]

    def _bounded(self, text: str, scrub: Callable[[str], str]) -> str:
        text = scrub(redact_sensitive_text(_to_text(text)))
        limit = self.options.output_max_chars
        if len(text) > limit:
            return text[:limit]
        return text

    def _launch(
        self,
        step: str,
        argv: list[str],
        cwd: Path,
        timeout: float,
        env: dict[str, str],
        result: RustRunResult,
        scrub: Callable[[str], str],
        *,
        cpu_time_sec: float | None = None,
    ) -> tuple[ProcessOutcome | None, int]:
        blocked = authorize_host_command(argv, self._policy, env=env, which=self._which)
        if blocked is not None:
            result.status = RustRunStatus.COMMAND_BLOCKED
            result.detail = f"{step}: {blocked}"
            return None, 0
        launch = list(argv)
        if cpu_time_sec is not None and not self._windows:
            launch = posix_rlimit_launch_args(
                launch, cpu_time_sec=cpu_time_sec, memory_bytes=None, python_executable=sys.executable
            )
        started = self._clock_ns()
        outcome = self._process_runner(launch, cwd, timeout, env)
        elapsed = max(0, int(self._clock_ns() - started))
        result.commands.append(
            RustCommandRecord(
                step=step,
                argv=self._record_argv(argv, scrub),
                returncode=outcome.returncode,
                timed_out=outcome.timed_out,
                elapsed_ns=elapsed,
            )
        )
        if outcome.spawn_error is not None:
            result.status = RustRunStatus.SPAWN_ERROR
            result.detail = f"{step}: {scrub(outcome.spawn_error)}"
            return None, elapsed
        return outcome, elapsed

    def _tail_feedback(self, text: str, scrub: Callable[[str], str]) -> str:
        cleaned = scrub(redact_sensitive_text(_to_text(text))).strip()
        limit = self.options.max_feedback_chars
        if len(cleaned) > limit:
            cleaned = "..." + cleaned[-(limit - 3):]
        return cleaned

    # -- main entry --------------------------------------------------------

    def run(self, workspace: Path) -> RustRunResult:
        """Copy ``workspace`` into a fresh scratch dir, build, run and score it."""
        options = self.options
        result = RustRunResult(status=RustRunStatus.OK, mode=options.mode)
        run_started = self._clock_ns()
        scratch = Path(
            tempfile.mkdtemp(
                prefix="libreevolve-rust-",
                dir=None if self._scratch_parent is None else str(self._scratch_parent),
            )
        )
        try:
            layout = RustLayout.under(scratch, options)
            for directory in (layout.home, layout.target_dir):
                directory.mkdir(parents=True, exist_ok=True)
            if options.cargo_home_mode == CARGO_HOME_ISOLATED:
                layout.cargo_home.mkdir(parents=True, exist_ok=True)
            env = build_rust_env(
                layout,
                options,
                host_env=self._host_env,
                windows=self._windows,
                home_dir=self._home_dir,
            )
            rustc, cargo, missing = self.resolve_toolchain(env)
            if missing:
                result.status = RustRunStatus.TOOLCHAIN_UNAVAILABLE
                result.detail = f"missing: {missing}"
                result.feedback = f"Rust toolchain unavailable ({missing} not on PATH); candidate skipped."
                return result
            _copy_workspace(Path(workspace), layout.workspace)
            scrub = self._scrubber(layout)
            if options.mode == MODE_RUSTC:
                assert rustc is not None
                self._run_rustc(rustc, layout, env, result, scrub)
            else:
                assert cargo is not None
                self._run_cargo(cargo, layout, env, result, scrub)
            return result
        finally:
            result.elapsed_ns = max(0, int(self._clock_ns() - run_started))
            if not options.keep_scratch:
                shutil.rmtree(scratch, ignore_errors=True)

    def _apply_diagnostics(
        self,
        result: RustRunResult,
        stream: str,
        layout: RustLayout,
        scrub: Callable[[str], str],
        tool: str,
    ) -> None:
        parsed = parse_rust_diagnostics(
            stream,
            roots=(str(layout.workspace),),
            max_message_chars=self.options.max_message_chars,
            scrub=scrub,
        )
        result.diagnostics = result.diagnostics.merged(parsed)
        result.feedback = format_rust_feedback(
            result.diagnostics,
            max_items=self.options.max_diagnostics,
            max_chars=self.options.max_feedback_chars,
            tool=tool,
        )

    def _run_rustc(
        self,
        rustc: str,
        layout: RustLayout,
        env: dict[str, str],
        result: RustRunResult,
        scrub: Callable[[str], str],
    ) -> None:
        options = self.options
        argv = build_rustc_command(rustc, layout, options, windows=self._windows)
        outcome, _ = self._launch(
            "build", argv, layout.workspace, options.build_timeout_sec, env, result, scrub
        )
        if outcome is None:
            return
        self._apply_diagnostics(result, outcome.stderr, layout, scrub, "rustc")
        if outcome.timed_out:
            result.status = RustRunStatus.BUILD_TIMEOUT
            result.detail = f"build exceeded {options.build_timeout_sec:g}s"
            return
        binary = rustc_binary_path(layout, windows=self._windows)
        if outcome.returncode != 0 or result.diagnostics.error_count:
            result.status = RustRunStatus.BUILD_FAILED
            result.detail = f"rustc exited {outcome.returncode}"
            if not result.feedback:
                result.feedback = self._tail_feedback(outcome.stderr, scrub)
            return
        if not binary.is_file():
            result.status = RustRunStatus.BUILD_FAILED
            result.detail = "rustc produced no binary"
            return
        samples: list[int] = []
        cpu_limit = options.run_cpu_time_sec
        for repeat in range(options.benchmark_repeats):
            run_outcome, elapsed = self._launch(
                f"run[{repeat}]",
                [str(binary), *options.run_args],
                layout.workspace,
                options.run_timeout_sec,
                env,
                result,
                scrub,
                cpu_time_sec=cpu_limit,
            )
            if run_outcome is None:
                return
            if repeat == 0:
                result.stdout = self._bounded(run_outcome.stdout, scrub)
                result.stderr = self._bounded(run_outcome.stderr, scrub)
            if run_outcome.timed_out:
                result.status = RustRunStatus.RUN_TIMEOUT
                result.detail = f"run exceeded {options.run_timeout_sec:g}s"
                return
            if run_outcome.returncode != 0:
                result.status = RustRunStatus.RUN_FAILED
                result.detail = f"candidate exited {run_outcome.returncode}"
                result.feedback = self._tail_feedback(run_outcome.stderr or run_outcome.stdout, scrub)
                return
            samples.append(max(1, elapsed))
        result.timing = RustTiming(tuple(samples), source="wall_clock_process_ns")
        result.score = timing_score(result.timing.median_ns)

    def _run_cargo(
        self,
        cargo: str,
        layout: RustLayout,
        env: dict[str, str],
        result: RustRunResult,
        scrub: Callable[[str], str],
    ) -> None:
        options = self.options
        tool = "cargo"
        if options.clippy:
            clippy_outcome, _ = self._launch(
                "clippy",
                build_clippy_command(cargo, layout, options),
                layout.workspace,
                options.build_timeout_sec,
                env,
                result,
                scrub,
            )
            if clippy_outcome is None:
                return
            if clippy_outcome.timed_out:
                result.status = RustRunStatus.BUILD_TIMEOUT
                result.detail = f"clippy exceeded {options.build_timeout_sec:g}s"
                return
            stderr = _to_text(clippy_outcome.stderr)
            if "no such command" in stderr and "clippy" in stderr:
                result.clippy_available = False
            else:
                result.clippy_available = True
                tool = "cargo clippy"
                # Clippy lints are advisory feedback; real errors are found by the build.
                parsed = parse_rust_diagnostics(
                    clippy_outcome.stdout,
                    roots=(str(layout.workspace),),
                    max_message_chars=options.max_message_chars,
                    scrub=scrub,
                )
                result.diagnostics = RustDiagnostics(
                    tuple(item for item in parsed.items if item.level == "warning")
                )
        build, _ = self._launch(
            "build",
            build_cargo_build_command(cargo, layout, options),
            layout.workspace,
            options.build_timeout_sec,
            env,
            result,
            scrub,
        )
        if build is None:
            return
        self._apply_diagnostics(result, build.stdout, layout, scrub, tool)
        if build.timed_out:
            result.status = RustRunStatus.BUILD_TIMEOUT
            result.detail = f"build exceeded {options.build_timeout_sec:g}s"
            return
        if build.returncode != 0 or result.diagnostics.error_count:
            result.status = RustRunStatus.BUILD_FAILED
            result.detail = f"cargo exited {build.returncode}"
            if not result.diagnostics.error_count:
                result.feedback = self._tail_feedback(build.stderr, scrub)
            return
        run, _ = self._launch(
            "run",
            build_cargo_run_command(cargo, layout, options),
            layout.workspace,
            options.run_timeout_sec,
            env,
            result,
            scrub,
        )
        if run is None:
            return
        result.stdout = self._bounded(run.stdout, scrub)
        result.stderr = self._bounded(run.stderr, scrub)
        if run.timed_out:
            result.status = RustRunStatus.RUN_TIMEOUT
            result.detail = f"run exceeded {options.run_timeout_sec:g}s"
            return
        counts = parse_test_counts(run.stdout)
        result.tests = counts
        if run.returncode != 0 or counts.failed:
            result.status = RustRunStatus.TEST_FAILED
            result.detail = f"{counts.failed} failed, {counts.passed} passed (exit {run.returncode})"
            result.feedback = self._tail_feedback(run.stdout + "\n" + run.stderr, scrub)
            return
        if options.mode == MODE_CARGO_BENCH:
            result.benchmarks = parse_bench_ns(run.stdout)
            if not result.benchmarks:
                result.status = RustRunStatus.RUN_FAILED
                result.detail = "no libtest 'ns/iter' benchmark lines found"
                return
            total = sum(result.benchmarks.values())
            result.timing = RustTiming(
                tuple(result.benchmarks[name] for name in sorted(result.benchmarks)),
                source="libtest_bench_ns_per_iter",
            )
            result.score = timing_score(total)
            return
        if counts.total == 0:
            result.status = RustRunStatus.TEST_FAILED
            result.detail = "no tests ran"
            return
        result.score = counts.passed / counts.total


def run_rust_candidate(
    workspace: Path,
    options: RustRunnerOptions | None = None,
    **runner_kwargs: object,
) -> RustRunResult:
    """Convenience wrapper: ``RustRunner(options, **kwargs).run(workspace)``."""
    return RustRunner(options, **runner_kwargs).run(workspace)  # type: ignore[arg-type]
