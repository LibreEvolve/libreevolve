"""Offline Verilog/SystemVerilog simulation and synthesis runner (arXiv:2506.13131 §3.3.3).

AlphaEvolve improved TPU arithmetic circuits by evolving Verilog RTL that had
to stay functionally equivalent while using less area.  This module scores one
RTL candidate workspace on the local host with open-source tools:

Simulation
    ``iverilog`` compiles the design and testbench to a ``vvp`` image, which
    ``vvp -n`` then runs (``simulator="iverilog"``).  With
    ``simulator="verilator"``, ``verilator --binary`` (Verilator 5 or newer)
    builds a C++ model that is then run.  ``simulator="auto"`` picks Icarus
    when ``iverilog`` and ``vvp`` are both on ``PATH``, else Verilator.
Synthesis (optional)
    ``yosys -s synth.ys`` runs ``read_verilog``, ``synth -top <synth_top>``
    (``-flatten``, plus ``-lut <k>`` when ``lut_size`` is set), ``ltp -noff``
    and ``stat``.  The ``stat`` report is written both as text and, where the
    installed Yosys supports it, with ``stat -json``.  The script goes in a
    file rather than ``-p`` so paths need no shell or Windows command-line
    quoting.

Testbench output convention
---------------------------

The runner reads the simulator's standard output line by line (CRLF and
invalid UTF-8 are tolerated).  Leading whitespace is ignored and tokens are
case-sensitive:

* ``PASS`` or ``PASS <text>`` / ``PASS: <text>``: one passing check.
* ``FAIL`` or ``FAIL <text>`` / ``FAIL: <text>``: one failing check.
* ``CYCLES=<n>``: the clock cycles the design needed, a non-negative decimal
  integer.  When several appear, the last one wins.

A simulation passes when the process exits 0, at least one ``PASS`` line was
printed and no ``FAIL`` line was.  A run that exits 0 with neither line is a
``parse_error``: the testbench did not follow the convention.  Example::

    if (sum !== expected) $display("FAIL: sum=%0d expected=%0d", sum, expected);
    else $display("PASS");
    $display("CYCLES=%0d", cycles);
    $finish;

Synthesis metrics
-----------------

All metrics are integers, so results compare exactly across platforms:
``cells`` (total cells), ``wires``, ``lut_cells`` (``$lut`` cells),
``gate_cells`` (Yosys internal ``$_*_`` gate cells, which ``synth`` maps to
when no LUT target is given), ``ltp_depth`` (the longest topological path
reported by ``ltp -noff``, a logic-depth proxy for the longest combinational
path), ``cells_by_type`` and, when a liberty-mapped flow reports it,
``chip_area_milli`` (``Chip area`` times 1000, rounded half-even).  Raw floats
are never stored or compared.

Honesty boundaries
------------------

* This is a **local subprocess**, not a security sandbox.  Testbench system
  tasks such as ``$system`` or file I/O run with the user's privileges.
* Each run gets a private scratch copy of the workspace (regular files only,
  links skipped), a scratch ``HOME`` and a child environment built from
  scratch: only ``PATH`` and a few platform and Verilator variables are
  forwarded, never provider keys.
* An optional ``external_command_policy`` mapping is checked with
  :func:`~libreevolve.core.candidate_runner.authorize_host_command` before each
  launch (deny, basename allowlist, resolved-path allowlist).  Its resource
  limits are not enforced here.
* When ``sim_cpu_time_sec`` is set, the simulation run (not the compile or
  synthesis) is wrapped on POSIX with
  :func:`~libreevolve.core.compute_budget.posix_rlimit_launch_args`, which sets
  ``RLIMIT_CPU`` and ``RLIMIT_CORE=0`` (#645/#811).  Windows has no such limit
  here.  Every step has a wall-clock timeout that kills the owned process tree
  through the injected process runner.
* ``ltp_depth`` counts cells on the longest path of the synthesized netlist.
  It is not a timing analysis and says nothing about a particular process
  node.
* Tool versions are recorded as the tools report them; nothing here checks
  that a version is supported.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
import enum
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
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

VERILOG_RUNNER_SCHEMA = "libreevolve.verilog_runner_result.v1"
VERILOG_LANGUAGE = "verilog"

SIMULATOR_IVERILOG = "iverilog"
SIMULATOR_VERILATOR = "verilator"
SIMULATOR_AUTO = "auto"
SIMULATORS = (SIMULATOR_IVERILOG, SIMULATOR_VERILATOR, SIMULATOR_AUTO)

SYNTHESIS_OFF = "off"
SYNTHESIS_OPTIONAL = "optional"
SYNTHESIS_REQUIRED = "required"
SYNTHESIS_MODES = (SYNTHESIS_OFF, SYNTHESIS_OPTIONAL, SYNTHESIS_REQUIRED)

SCORE_PASS_RATIO = "pass_ratio"
SCORE_CYCLES = "cycles"
SCORE_CELLS = "cells"
SCORE_LTP_DEPTH = "ltp_depth"
SCORE_METRICS = (SCORE_PASS_RATIO, SCORE_CYCLES, SCORE_CELLS, SCORE_LTP_DEPTH)

IVERILOG_GENERATIONS = ("2001", "2005", "2005-sv", "2009", "2012")
_SV_GENERATIONS = ("2005-sv", "2009", "2012")
VERILOG_SOURCE_SUFFIXES = (".v", ".sv")

MAX_TIMEOUT_SEC = 86_400.0
MAX_DIAGNOSTIC_ITEMS = 64
DEFAULT_OUTPUT_MAX_CHARS = 20_000
VERSION_PROBE_TIMEOUT_SEC = 10.0
_NS_PER_SEC = 1_000_000_000

_POSIX_PASSTHROUGH = ("PATH", "TMPDIR", "VERILATOR_ROOT", "CC", "CXX", "MAKE")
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
    "VERILATOR_ROOT",
    "CC",
    "CXX",
    "MAKE",
)

_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,127}$")
_PASS_RE = re.compile(r"^PASS(?:$|[\s:])")
_FAIL_RE = re.compile(r"^FAIL(?:$|[\s:])")
_CYCLES_RE = re.compile(r"^CYCLES=(\d{1,18})\s*$")

# iverilog: ``file.v:12: syntax error`` / ``file.v:5: error: Unknown module``.
_IVERILOG_DIAG_RE = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\s][^:]*?):(?P<line>\d+):\s*(?:(?P<level>error|warning|sorry):\s*)?(?P<msg>.+)$"
)
# Verilator: ``%Error: file.v:5:3: msg`` / ``%Warning-WIDTH: file.v:7:9: msg``.
_VERILATOR_DIAG_RE = re.compile(
    r"^%(?P<level>Error|Warning)(?:-(?P<code>[A-Z0-9_]+))?:\s*"
    r"(?:(?P<file>(?:[A-Za-z]:)?[^:\s][^:]*?):(?P<line>\d+):(?:(?P<col>\d+):)?\s*)?(?P<msg>.*)$"
)
# Yosys: ``file.v:3: ERROR: msg`` or ``ERROR: msg``.
_YOSYS_DIAG_RE = re.compile(
    r"^(?:(?P<file>(?:[A-Za-z]:)?[^:\s][^:]*?):(?P<line>\d+):\s*)?(?P<level>ERROR|Warning):\s*(?P<msg>.+)$"
)
_IVERILOG_NOISE_RE = re.compile(r"^\d+ error\(s\) during elaboration\.?$|^I give up\.?$")

_STAT_WIRES_RE = re.compile(r"^\s*(?:Number of wires:\s*(\d+)|(\d+)\s+wires)\s*$")
_STAT_CELLS_RE = re.compile(r"^\s*(?:Number of cells:\s*(\d+)|(\d+)\s+cells)\s*$")
_STAT_CELL_TYPE_OLD_RE = re.compile(r"^\s+(\$\S+|\\?[A-Za-z_]\S*)\s+(\d+)\s*$")
_STAT_CELL_TYPE_NEW_RE = re.compile(r"^\s+(\d+)\s+(?:[\d.]+\s+)?(\$\S+|\\?[A-Za-z_]\S*)\s*$")
_STAT_NON_CELL_WORDS = frozenset({"wires", "cells", "ports", "memories", "processes", "submodules"})
_STAT_AREA_RE = re.compile(r"Chip area for (?:top )?module '?[^:]*'?:\s*([0-9.]+(?:[eE][-+]?\d+)?)")
_STAT_MODULE_RE = re.compile(r"^===\s*(\S+)\s*===\s*$")
_STAT_DESIGN_RE = re.compile(r"^===\s*design hierarchy\s*===\s*$")
_LTP_RE = re.compile(r"Longest topological path in (\S+) \(length=(\d+)\)")

_VERSION_PATTERNS: dict[str, re.Pattern[str]] = {
    "iverilog": re.compile(r"Icarus Verilog version (\S+)"),
    "vvp": re.compile(r"Icarus Verilog runtime version (\S+)"),
    "verilator": re.compile(r"Verilator (\d\S*)"),
    "yosys": re.compile(r"Yosys (\d\S*)"),
}


class VerilogRunnerConfigError(ValueError):
    """Raised when :class:`VerilogRunnerOptions` are invalid."""


class VerilogRunStatus(str, enum.Enum):
    """Typed outcome of one Verilog candidate run."""

    OK = "ok"
    COMPILE_FAILED = "compile_failed"
    COMPILE_TIMEOUT = "compile_timeout"
    SIM_FAILED = "sim_failed"
    SIM_TIMEOUT = "sim_timeout"
    SYNTH_FAILED = "synth_failed"
    SYNTH_TIMEOUT = "synth_timeout"
    PARSE_ERROR = "parse_error"
    TOOL_UNAVAILABLE = "tool_unavailable"
    COMMAND_BLOCKED = "command_blocked"
    SPAWN_ERROR = "spawn_error"


# Mapping onto the existing ``candidate_runner`` failure reasons, so a Verilog
# stage reports ``error`` strings the evaluator already understands.
FAILURE_REASON_BY_STATUS: dict[VerilogRunStatus, str | None] = {
    VerilogRunStatus.OK: None,
    VerilogRunStatus.COMPILE_FAILED: "candidate_runner_build_failed",
    VerilogRunStatus.COMPILE_TIMEOUT: "candidate_build_timeout",
    VerilogRunStatus.SIM_FAILED: "candidate_runner_run_failed",
    VerilogRunStatus.SIM_TIMEOUT: "candidate_runner_timeout",
    VerilogRunStatus.SYNTH_FAILED: "candidate_runner_build_failed",
    VerilogRunStatus.SYNTH_TIMEOUT: "candidate_build_timeout",
    VerilogRunStatus.PARSE_ERROR: "candidate_runner_run_failed",
    VerilogRunStatus.TOOL_UNAVAILABLE: "candidate_runner_toolchain_unavailable",
    VerilogRunStatus.COMMAND_BLOCKED: "candidate_runner_command_blocked",
    VerilogRunStatus.SPAWN_ERROR: "candidate_runner_spawn_error",
}


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


def _positive_timeout(label: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VerilogRunnerConfigError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or number <= 0 or number > MAX_TIMEOUT_SEC:
        raise VerilogRunnerConfigError(f"{label} must be in (0, {MAX_TIMEOUT_SEC:g}]")
    return number


def _bounded_int(label: str, value: object, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise VerilogRunnerConfigError(f"{label} must be an integer")
    if value < minimum or value > maximum:
        raise VerilogRunnerConfigError(f"{label} must be in [{minimum}, {maximum}]")
    return value


def _safe_relative_path(label: str, value: object) -> str:
    if not isinstance(value, str) or not _SAFE_PATH_RE.fullmatch(value):
        raise VerilogRunnerConfigError(f"{label} must be a relative POSIX path")
    if any(part in ("..", ".") for part in PurePosixPath(value).parts):
        raise VerilogRunnerConfigError(f"{label} must not contain '.' or '..'")
    return value


def _identifier(label: str, value: object) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise VerilogRunnerConfigError(f"{label} must be a Verilog identifier")
    return value


@dataclass(frozen=True)
class VerilogRunnerOptions:
    """Runner-local options.

    These live here, not in ``Config``: plumbing them through ``Config`` and
    problem YAML is a follow-up.  ``sources`` lists design files relative to
    the workspace; empty means every ``.v``/``.sv`` file except the testbench,
    in sorted order.
    """

    simulator: str = SIMULATOR_IVERILOG
    testbench: str = "tb.v"
    top: str = "tb"
    sources: tuple[str, ...] = ()
    include_dirs: tuple[str, ...] = ()
    generation: str = "2012"
    synthesis: str = SYNTHESIS_OFF
    synth_top: str | None = None
    lut_size: int | None = None
    score_metric: str = SCORE_PASS_RATIO
    compile_timeout_sec: float = 60.0
    sim_timeout_sec: float = 30.0
    synth_timeout_sec: float = 120.0
    sim_cpu_time_sec: float | None = None
    iverilog_executable: str = "iverilog"
    vvp_executable: str = "vvp"
    verilator_executable: str = "verilator"
    yosys_executable: str = "yosys"
    extra_env_passthrough: tuple[str, ...] = ()
    capture_versions: bool = True
    max_diagnostics: int = 8
    max_message_chars: int = 300
    max_feedback_chars: int = 4000
    output_max_chars: int = DEFAULT_OUTPUT_MAX_CHARS
    keep_scratch: bool = False

    def __post_init__(self) -> None:
        if self.simulator not in SIMULATORS:
            raise VerilogRunnerConfigError(f"simulator must be one of {list(SIMULATORS)}")
        if self.synthesis not in SYNTHESIS_MODES:
            raise VerilogRunnerConfigError(f"synthesis must be one of {list(SYNTHESIS_MODES)}")
        if self.score_metric not in SCORE_METRICS:
            raise VerilogRunnerConfigError(f"score_metric must be one of {list(SCORE_METRICS)}")
        if self.generation not in IVERILOG_GENERATIONS:
            raise VerilogRunnerConfigError(f"generation must be one of {list(IVERILOG_GENERATIONS)}")
        _safe_relative_path("testbench", self.testbench)
        if PurePosixPath(self.testbench).suffix not in VERILOG_SOURCE_SUFFIXES:
            raise VerilogRunnerConfigError("testbench must be a .v or .sv file")
        _identifier("top", self.top)
        sources = tuple(self.sources)
        for source in sources:
            _safe_relative_path("sources[]", source)
            if source == self.testbench:
                raise VerilogRunnerConfigError("sources must not repeat the testbench")
        if len(set(sources)) != len(sources):
            raise VerilogRunnerConfigError("sources must not contain duplicates")
        object.__setattr__(self, "sources", sources)
        include_dirs = tuple(self.include_dirs)
        for directory in include_dirs:
            _safe_relative_path("include_dirs[]", directory)
        object.__setattr__(self, "include_dirs", include_dirs)
        if self.synthesis != SYNTHESIS_OFF:
            _identifier("synth_top", self.synth_top)
        elif self.synth_top is not None:
            _identifier("synth_top", self.synth_top)
        if self.lut_size is not None:
            _bounded_int("lut_size", self.lut_size, 2, 8)
        if self.score_metric in (SCORE_CELLS, SCORE_LTP_DEPTH) and self.synthesis != SYNTHESIS_REQUIRED:
            raise VerilogRunnerConfigError(
                f"score_metric {self.score_metric!r} needs synthesis='required'"
            )
        for label in ("compile_timeout_sec", "sim_timeout_sec", "synth_timeout_sec"):
            object.__setattr__(self, label, _positive_timeout(label, getattr(self, label)))
        if self.sim_cpu_time_sec is not None:
            object.__setattr__(
                self, "sim_cpu_time_sec", _positive_timeout("sim_cpu_time_sec", self.sim_cpu_time_sec)
            )
        for label in (
            "iverilog_executable",
            "vvp_executable",
            "verilator_executable",
            "yosys_executable",
        ):
            value = getattr(self, label)
            if not isinstance(value, str) or not value or "\x00" in value:
                raise VerilogRunnerConfigError(f"{label} must be a non-empty string")
        passthrough = tuple(self.extra_env_passthrough)
        if not all(
            isinstance(n, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_()]*", n) for n in passthrough
        ):
            raise VerilogRunnerConfigError("extra_env_passthrough must be variable names")
        object.__setattr__(self, "extra_env_passthrough", passthrough)
        for label in ("capture_versions", "keep_scratch"):
            if not isinstance(getattr(self, label), bool):
                raise VerilogRunnerConfigError(f"{label} must be a boolean")
        _bounded_int("max_diagnostics", self.max_diagnostics, 0, MAX_DIAGNOSTIC_ITEMS)
        _bounded_int("max_message_chars", self.max_message_chars, 16, 10_000)
        _bounded_int("max_feedback_chars", self.max_feedback_chars, 64, 100_000)
        _bounded_int("output_max_chars", self.output_max_chars, 0, 1_000_000)

    @property
    def system_verilog(self) -> bool:
        return self.generation in _SV_GENERATIONS


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def _to_text(data: bytes | str) -> str:
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _clean_message(text: str, limit: int, scrub: Callable[[str], str]) -> str:
    first = text.strip().split("\n", 1)[0].strip()
    first = scrub(redact_sensitive_text(first))
    first = "".join(ch if ch.isprintable() else "?" for ch in first)
    if len(first) > limit:
        first = first[: max(0, limit - 3)].rstrip() + "..."
    return first


def _display_path(file_name: str, roots: Sequence[str]) -> str:
    normalized = file_name.strip().replace("\\", "/")
    for root in roots:
        prefix = root.replace("\\", "/").rstrip("/") + "/"
        if root and normalized.startswith(prefix):
            return normalized[len(prefix):]
    if normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.startswith("/") or PureWindowsPath(file_name.strip()).drive:
        # Never surface host paths outside the candidate workspace.
        return "<external>/" + PurePosixPath(normalized).name
    return normalized


def _identity(text: str) -> str:
    return text


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerilogDiagnostic:
    """One compiler, simulator or synthesis diagnostic reduced to prompt-safe fields."""

    tool: str
    level: str
    message: str
    file: str | None = None
    line: int | None = None
    column: int | None = None
    code: str | None = None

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
            "tool": self.tool,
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
class VerilogDiagnostics:
    """Parsed diagnostics, deduplicated, errors before warnings."""

    items: tuple[VerilogDiagnostic, ...] = ()

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def error_count(self) -> int:
        return sum(1 for item in self.items if item.level == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for item in self.items if item.level == "warning")

    def merged(self, other: "VerilogDiagnostics") -> "VerilogDiagnostics":
        return VerilogDiagnostics(_order_and_dedupe([*self.items, *other.items]))


def _order_and_dedupe(items: Iterable[VerilogDiagnostic]) -> tuple[VerilogDiagnostic, ...]:
    seen: set[VerilogDiagnostic] = set()
    unique: list[VerilogDiagnostic] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    errors = [item for item in unique if item.level == "error"]
    others = [item for item in unique if item.level != "error"]
    return tuple(errors + others)


def _normal_level(raw: str | None, message: str) -> str:
    lowered = (raw or "").lower()
    if lowered in ("warning",):
        return "warning"
    if lowered in ("error", "sorry"):
        return "error"
    # iverilog prints bare ``file:line: syntax error`` with no level token.
    return "warning" if message.lower().startswith("warning") else "error"


def _make_diagnostic(
    tool: str,
    level: str,
    message: str,
    file: str | None,
    line: str | None,
    column: str | None,
    code: str | None,
    *,
    roots: Sequence[str],
    max_message_chars: int,
    scrub: Callable[[str], str],
) -> VerilogDiagnostic:
    shown_file = None
    if file:
        shown_file = _clean_message(_display_path(file, roots), 256, scrub)
    return VerilogDiagnostic(
        tool=tool,
        level=level,
        message=_clean_message(message, max_message_chars, scrub) or "(no message)",
        file=shown_file,
        line=int(line) if line else None,
        column=int(column) if column else None,
        code=code,
    )


def parse_verilog_diagnostics(
    data: bytes | str,
    *,
    tool: str,
    roots: Sequence[str] = (),
    max_message_chars: int = 300,
    scrub: Callable[[str], str] = _identity,
) -> VerilogDiagnostics:
    """Parse ``iverilog``, ``verilator`` or ``yosys`` diagnostic lines.

    ``tool`` selects the line grammar (``iverilog``/``vvp``, ``verilator`` or
    ``yosys``).  Accepts raw bytes (invalid UTF-8 is replaced), CRLF line
    endings and unrelated lines, which are skipped.
    """
    if tool in ("iverilog", "vvp"):
        pattern = _IVERILOG_DIAG_RE
    elif tool == "verilator":
        pattern = _VERILATOR_DIAG_RE
    elif tool == "yosys":
        pattern = _YOSYS_DIAG_RE
    else:
        raise ValueError(f"unknown diagnostic tool {tool!r}")
    items: list[VerilogDiagnostic] = []
    for raw_line in _to_text(data).split("\n"):
        line = raw_line.strip()
        if not line or _IVERILOG_NOISE_RE.match(line):
            continue
        match = pattern.match(line)
        if match is None:
            continue
        groups = match.groupdict()
        message = groups.get("msg") or ""
        if tool == "verilator":
            if message.startswith("Exiting due to"):
                continue
            level = "error" if groups["level"] == "Error" else "warning"
        else:
            level = _normal_level(groups.get("level"), message)
        items.append(
            _make_diagnostic(
                tool,
                level,
                message,
                groups.get("file"),
                groups.get("line"),
                groups.get("col"),
                groups.get("code"),
                roots=roots,
                max_message_chars=max_message_chars,
                scrub=scrub,
            )
        )
    return VerilogDiagnostics(_order_and_dedupe(items))


def format_verilog_feedback(
    diagnostics: VerilogDiagnostics,
    *,
    max_items: int = 8,
    max_chars: int = 4000,
    tool: str = "iverilog",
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
# Testbench output
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TestbenchReport:
    """Counts parsed from the documented ``PASS``/``FAIL``/``CYCLES=`` convention."""

    __test__ = False  # not a pytest class

    passes: int = 0
    failures: int = 0
    cycles: int | None = None
    first_failure: str | None = None

    @property
    def checks(self) -> int:
        return self.passes + self.failures

    @property
    def follows_convention(self) -> bool:
        return self.checks > 0

    @property
    def passed(self) -> bool:
        return self.passes > 0 and self.failures == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "passes": self.passes,
            "failures": self.failures,
            "cycles": self.cycles,
            "first_failure": self.first_failure,
        }


def parse_testbench_output(
    output: bytes | str,
    *,
    max_message_chars: int = 300,
    scrub: Callable[[str], str] = _identity,
) -> TestbenchReport:
    """Count ``PASS``/``FAIL`` lines and read the last ``CYCLES=<n>`` line."""
    passes = failures = 0
    cycles: int | None = None
    first_failure: str | None = None
    for raw_line in _to_text(output).split("\n"):
        line = raw_line.strip()
        if _PASS_RE.match(line):
            passes += 1
        elif _FAIL_RE.match(line):
            failures += 1
            if first_failure is None:
                first_failure = _clean_message(line, max_message_chars, scrub)
        else:
            match = _CYCLES_RE.match(line)
            if match:
                cycles = int(match.group(1))
    return TestbenchReport(passes, failures, cycles, first_failure)


# ---------------------------------------------------------------------------
# Synthesis output
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SynthesisMetrics:
    """Integer synthesis metrics parsed from Yosys ``stat`` and ``ltp``."""

    cells: int
    wires: int | None = None
    cells_by_type: tuple[tuple[str, int], ...] = ()
    ltp_depth: int | None = None
    chip_area_milli: int | None = None
    source: str = "stat_text"

    @property
    def lut_cells(self) -> int:
        return sum(count for name, count in self.cells_by_type if name.startswith("$lut"))

    @property
    def gate_cells(self) -> int:
        return sum(count for name, count in self.cells_by_type if name.startswith("$_"))

    def with_ltp(self, depth: int | None) -> "SynthesisMetrics":
        return SynthesisMetrics(
            cells=self.cells,
            wires=self.wires,
            cells_by_type=self.cells_by_type,
            ltp_depth=depth,
            chip_area_milli=self.chip_area_milli,
            source=self.source,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "cells": self.cells,
            "wires": self.wires,
            "lut_cells": self.lut_cells,
            "gate_cells": self.gate_cells,
            "ltp_depth": self.ltp_depth,
            "chip_area_milli": self.chip_area_milli,
            "cells_by_type": dict(self.cells_by_type),
        }


def _area_milli(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value < 0:
        return None
    return int((value * 1000).to_integral_value(rounding=ROUND_HALF_EVEN))


def _clean_cell_name(name: str) -> str:
    return name[1:] if name.startswith("\\") else name


def parse_yosys_stat_text(output: bytes | str, *, top: str | None = None) -> SynthesisMetrics | None:
    """Parse the text ``stat`` report of classic (``Number of cells:``) and newer Yosys.

    With a hierarchy, the ``design hierarchy`` totals win; otherwise the
    ``=== <top> ===`` section, else the last module section.  Returns ``None``
    when no cell count is present.
    """
    sections: dict[str, dict[str, object]] = {}
    order: list[str] = []
    current: str | None = None
    for raw_line in _to_text(output).split("\n"):
        if _STAT_DESIGN_RE.match(raw_line.strip()):
            current = "<design>"
        else:
            module = _STAT_MODULE_RE.match(raw_line.strip())
            if module:
                current = _clean_cell_name(module.group(1))
        if current is None:
            continue
        if current not in sections:
            sections[current] = {"cells": None, "wires": None, "types": {}, "area": None}
            order.append(current)
        section = sections[current]
        wires = _STAT_WIRES_RE.match(raw_line)
        if wires:
            section["wires"] = int(wires.group(1) or wires.group(2))
            continue
        cells = _STAT_CELLS_RE.match(raw_line)
        if cells:
            section["cells"] = int(cells.group(1) or cells.group(2))
            continue
        area = _STAT_AREA_RE.search(raw_line)
        if area:
            section["area"] = _area_milli(area.group(1))
            continue
        types = section["types"]
        assert isinstance(types, dict)
        if section["cells"] is None:
            continue
        old = _STAT_CELL_TYPE_OLD_RE.match(raw_line)
        new = _STAT_CELL_TYPE_NEW_RE.match(raw_line)
        if new and new.group(2) not in _STAT_NON_CELL_WORDS:
            types[_clean_cell_name(new.group(2))] = int(new.group(1))
        elif old and not old.group(1).startswith(("Number", "Chip")):
            types[_clean_cell_name(old.group(1))] = int(old.group(2))
    chosen = None
    if "<design>" in sections and sections["<design>"]["cells"] is not None:
        chosen = sections["<design>"]
    elif top is not None and top in sections:
        chosen = sections[top]
    else:
        for name in reversed(order):
            if sections[name]["cells"] is not None:
                chosen = sections[name]
                break
    if chosen is None or chosen["cells"] is None:
        return None
    types = chosen["types"]
    assert isinstance(types, dict)
    return SynthesisMetrics(
        cells=int(chosen["cells"]),  # type: ignore[arg-type]
        wires=chosen["wires"],  # type: ignore[arg-type]
        cells_by_type=tuple(sorted(types.items())),
        chip_area_milli=chosen["area"],  # type: ignore[arg-type]
        source="stat_text",
    )


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def parse_yosys_stat_json(data: bytes | str, *, top: str | None = None) -> SynthesisMetrics | None:
    """Parse ``stat -json`` output (``{"design": ..., "modules": {...}}``).

    Accepts the JSON document alone or embedded in a Yosys log; returns
    ``None`` when no usable record is found.
    """
    text = _to_text(data)
    start = text.find("{")
    if start < 0:
        return None
    try:
        record, _ = json.JSONDecoder().raw_decode(text[start:])
    except (json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(record, Mapping):
        return None
    entry: object = record.get("design")
    modules = record.get("modules")
    if not isinstance(entry, Mapping) and isinstance(modules, Mapping):
        if top is not None:
            entry = modules.get(top, modules.get("\\" + top))
        if not isinstance(entry, Mapping) and len(modules) == 1:
            entry = next(iter(modules.values()))
    if not isinstance(entry, Mapping):
        return None
    cells = _non_negative_int(entry.get("num_cells"))
    if cells is None:
        return None
    by_type: dict[str, int] = {}
    raw_types = entry.get("num_cells_by_type")
    if isinstance(raw_types, Mapping):
        for name, count in raw_types.items():
            number = _non_negative_int(count)
            if isinstance(name, str) and number is not None:
                by_type[_clean_cell_name(name)] = number
    return SynthesisMetrics(
        cells=cells,
        wires=_non_negative_int(entry.get("num_wires")),
        cells_by_type=tuple(sorted(by_type.items())),
        chip_area_milli=_area_milli(entry.get("area")),
        source="stat_json",
    )


def parse_yosys_ltp(output: bytes | str) -> int | None:
    """Largest ``Longest topological path in <m> (length=N)`` value, if any."""
    lengths = [int(match.group(2)) for match in _LTP_RE.finditer(_to_text(output))]
    return max(lengths) if lengths else None


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolVersion:
    """Version string a tool printed, recorded for provenance."""

    tool: str
    executable: str
    version: str | None
    banner: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "tool": self.tool,
            "executable": self.executable,
            "version": self.version,
            "banner": self.banner,
        }


def version_probe_argv(tool: str, executable: str) -> list[str]:
    """Command that makes ``tool`` print its version banner."""
    if tool in ("iverilog", "vvp", "yosys"):
        return [executable, "-V"]
    if tool == "verilator":
        return [executable, "--version"]
    raise ValueError(f"unknown tool {tool!r}")


def parse_tool_version(tool: str, output: bytes | str, *, executable: str = "") -> ToolVersion:
    """Extract the version from a ``-V``/``--version`` banner (``None`` if absent)."""
    pattern = _VERSION_PATTERNS.get(tool)
    text = _to_text(output)
    banner = version = None
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        match = pattern.search(line) if pattern is not None else None
        if match:
            version = match.group(1)
            banner = _clean_message(line, 200, _identity)
            break
    name = PurePosixPath(executable.replace("\\", "/")).name if executable else tool
    return ToolVersion(tool=tool, executable=name, version=version, banner=banner)


# ---------------------------------------------------------------------------
# Command and environment construction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerilogLayout:
    """Per-run scratch layout; every path is private to one candidate run."""

    scratch: Path
    workspace: Path
    build_dir: Path
    home: Path

    @classmethod
    def under(cls, scratch: Path) -> "VerilogLayout":
        return cls(
            scratch=scratch,
            workspace=scratch / "workspace",
            build_dir=scratch / "build",
            home=scratch / "home",
        )

    @property
    def vvp_image(self) -> Path:
        return self.build_dir / "sim.vvp"

    @property
    def verilator_dir(self) -> Path:
        return self.build_dir / "obj_dir"

    @property
    def yosys_script(self) -> Path:
        return self.build_dir / "synth.ys"

    @property
    def stat_text(self) -> Path:
        return self.build_dir / "stat.txt"

    @property
    def stat_json(self) -> Path:
        return self.build_dir / "stat.json"

    @property
    def ltp_text(self) -> Path:
        return self.build_dir / "ltp.txt"


def _exe_name(stem: str, *, windows: bool) -> str:
    return f"{stem}.exe" if windows else stem


def build_verilog_env(
    layout: VerilogLayout,
    options: VerilogRunnerOptions,
    *,
    host_env: Mapping[str, str] | None = None,
    windows: bool | None = None,
) -> dict[str, str]:
    """Return a minimal child environment built from scratch."""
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
    env.update({"HOME": str(layout.home), "LC_ALL": "C"})
    if is_windows:
        env["USERPROFILE"] = str(layout.home)
    return env


def discover_sources(workspace: Path, options: VerilogRunnerOptions) -> list[str]:
    """Design files relative to ``workspace``, POSIX separators, sorted."""
    if options.sources:
        return list(options.sources)
    found: list[str] = []
    for current, dirnames, filenames in os.walk(workspace):
        current_path = Path(current)
        dirnames[:] = sorted(d for d in dirnames if not is_path_link(current_path / d))
        for name in sorted(filenames):
            path = current_path / name
            if path.suffix not in VERILOG_SOURCE_SUFFIXES or is_path_link(path):
                continue
            relative = path.relative_to(workspace).as_posix()
            if relative != options.testbench:
                found.append(relative)
    return sorted(found)


def build_iverilog_command(
    iverilog: str,
    layout: VerilogLayout,
    options: VerilogRunnerOptions,
    sources: Sequence[str],
) -> list[str]:
    """``iverilog`` compile command; cwd is the copied workspace."""
    argv = [iverilog, f"-g{options.generation}", "-Wall", "-s", options.top, "-o", str(layout.vvp_image)]
    for directory in options.include_dirs:
        argv.append(f"-I{directory}")
    argv.extend([*sources, options.testbench])
    return argv


def build_vvp_command(vvp: str, layout: VerilogLayout) -> list[str]:
    """``vvp -n`` run: ``-n`` makes ``$stop`` act like ``$finish`` (no prompt)."""
    return [vvp, "-n", str(layout.vvp_image)]


def build_verilator_command(
    verilator: str,
    layout: VerilogLayout,
    options: VerilogRunnerOptions,
    sources: Sequence[str],
) -> list[str]:
    """``verilator --binary`` build command (Verilator 5+); cwd is the workspace."""
    argv = [
        verilator,
        "--binary",
        "-j",
        "1",
        "-Wno-fatal",
        "--top-module",
        options.top,
        "--Mdir",
        str(layout.verilator_dir),
        "-o",
        f"V{options.top}",
    ]
    for directory in options.include_dirs:
        argv.append(f"-I{directory}")
    argv.extend([*sources, options.testbench])
    return argv


def verilator_binary_path(
    layout: VerilogLayout, options: VerilogRunnerOptions, *, windows: bool | None = None
) -> Path:
    is_windows = (os.name == "nt") if windows is None else windows
    return layout.verilator_dir / _exe_name(f"V{options.top}", windows=is_windows)


def _yosys_quote(value: str) -> str:
    if '"' in value or "\n" in value:
        raise VerilogRunnerConfigError("yosys script paths must not contain quotes or newlines")
    return f'"{value}"'


def build_yosys_script(
    layout: VerilogLayout,
    options: VerilogRunnerOptions,
    sources: Sequence[str],
    *,
    stat_json: bool = True,
) -> str:
    """Yosys script: read, ``synth -flatten``, ``ltp -noff`` and ``stat``.

    Paths are double-quoted and use forward slashes, which Yosys accepts on
    Windows too.
    """
    assert options.synth_top is not None
    read = ["read_verilog"]
    if options.system_verilog or any(src.endswith(".sv") for src in sources):
        read.append("-sv")
    for directory in options.include_dirs:
        read.append(f"-I{_yosys_quote(directory)}")
    read.extend(_yosys_quote(src) for src in sources)
    synth = f"synth -flatten -top {options.synth_top}"
    if options.lut_size is not None:
        synth += f" -lut {options.lut_size}"
    out = layout.build_dir.as_posix()
    lines = [
        " ".join(read),
        synth,
        f"tee -q -o {_yosys_quote(out + '/ltp.txt')} ltp -noff",
        f"tee -q -o {_yosys_quote(out + '/stat.txt')} stat",
    ]
    if stat_json:
        lines.append(f"tee -q -o {_yosys_quote(out + '/stat.json')} stat -json")
    return "\n".join(lines) + "\n"


def build_yosys_command(yosys: str, layout: VerilogLayout) -> list[str]:
    return [yosys, "-s", str(layout.yosys_script)]


def _yosys_supports_stat_json(version: str | None) -> bool:
    """``stat -json`` arrived in Yosys 0.10; unknown versions try it."""
    if version is None:
        return True
    match = re.match(r"(\d+)\.(\d+)", version)
    if match is None:
        return True
    return (int(match.group(1)), int(match.group(2))) >= (0, 10)


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class VerilogCommandRecord:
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
class VerilogRunResult:
    """Typed result of one Verilog candidate simulation (and optional synthesis)."""

    status: VerilogRunStatus
    simulator: str
    score: float | None = None
    feedback: str = ""
    detail: str | None = None
    diagnostics: VerilogDiagnostics = field(default_factory=VerilogDiagnostics)
    testbench: TestbenchReport | None = None
    synthesis: SynthesisMetrics | None = None
    synthesis_skipped: str | None = None
    tools: list[ToolVersion] = field(default_factory=list)
    commands: list[VerilogCommandRecord] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    elapsed_ns: int = 0

    @property
    def passed(self) -> bool:
        return self.status is VerilogRunStatus.OK

    @property
    def skipped(self) -> bool:
        """True when nothing ran because a required tool is missing."""
        return self.status is VerilogRunStatus.TOOL_UNAVAILABLE

    @property
    def failure_reason(self) -> str | None:
        return FAILURE_REASON_BY_STATUS[self.status]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": VERILOG_RUNNER_SCHEMA,
            "language": VERILOG_LANGUAGE,
            "simulator": self.simulator,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
            "skipped": self.skipped,
            "score": self.score,
            "detail": self.detail,
            "feedback": self.feedback,
            "sources": list(self.sources),
            "diagnostic_total": self.diagnostics.total,
            "diagnostic_errors": self.diagnostics.error_count,
            "diagnostic_warnings": self.diagnostics.warning_count,
            "diagnostics": [item.to_dict() for item in self.diagnostics.items],
            "testbench": None if self.testbench is None else self.testbench.to_dict(),
            "synthesis": None if self.synthesis is None else self.synthesis.to_dict(),
            "synthesis_skipped": self.synthesis_skipped,
            "tools": [tool.to_dict() for tool in self.tools],
            "commands": [command.to_dict() for command in self.commands],
            "elapsed_ns": self.elapsed_ns,
        }

    def metrics(self) -> dict[str, int | float | bool]:
        metrics: dict[str, int | float | bool] = {
            "is_valid": self.passed,
            "verilog_diagnostic_errors": self.diagnostics.error_count,
            "verilog_diagnostic_warnings": self.diagnostics.warning_count,
        }
        if self.score is not None:
            metrics["verilog_score"] = self.score
        if self.testbench is not None:
            metrics["verilog_tests_passed"] = self.testbench.passes
            metrics["verilog_tests_failed"] = self.testbench.failures
            if self.testbench.cycles is not None:
                metrics["verilog_cycles"] = self.testbench.cycles
        if self.synthesis is not None:
            metrics["verilog_cells"] = self.synthesis.cells
            metrics["verilog_lut_cells"] = self.synthesis.lut_cells
            metrics["verilog_gate_cells"] = self.synthesis.gate_cells
            if self.synthesis.wires is not None:
                metrics["verilog_wires"] = self.synthesis.wires
            if self.synthesis.ltp_depth is not None:
                metrics["verilog_ltp_depth"] = self.synthesis.ltp_depth
            if self.synthesis.chip_area_milli is not None:
                metrics["verilog_chip_area_milli"] = self.synthesis.chip_area_milli
        return metrics

    def to_stage_result(self, name: str = "verilog") -> "EvaluationStageResult":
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
            metadata={"verilog_runner": self.to_dict()},
        )


def inverse_score(value: int) -> float:
    """Higher is better and always positive: ``1 / max(1, value)``."""
    return 1.0 / max(1, int(value))


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


Which = Callable[..., str | None]


def _copy_workspace(source: Path, destination: Path) -> None:
    """Copy regular files only; links are skipped so nothing outside leaks in."""
    destination.mkdir(parents=True, exist_ok=True)
    for current, dirnames, filenames in os.walk(source):
        current_path = Path(current)
        dirnames[:] = sorted(d for d in dirnames if not is_path_link(current_path / d))
        relative = current_path.relative_to(source)
        (destination / relative).mkdir(parents=True, exist_ok=True)
        for name in sorted(filenames):
            path = current_path / name
            if is_path_link(path) or not path.is_file():
                continue
            shutil.copyfile(path, destination / relative / name)


_PLACEHOLDER_PATH_RE = re.compile(r"(\{(?:workspace|build|home|scratch)\})([^\s\"'`]*)")


def portable_placeholder_paths(text: str) -> str:
    """Use ``/`` after a scrubbed-path placeholder, so records match across OSes.

    ``{build}\\sim.vvp`` (Windows) becomes ``{build}/sim.vvp``.
    """
    return _PLACEHOLDER_PATH_RE.sub(lambda m: m.group(1) + m.group(2).replace("\\", "/"), text)


def _basename(executable: str) -> str:
    return PurePosixPath(executable.replace("\\", "/")).name


class VerilogRunner:
    """Simulate (and optionally synthesize) one Verilog candidate workspace offline.

    ``process_runner`` has the :data:`HostProcessRunner` signature used by
    ``candidate_runner``; ``which``/``clock_ns``/``host_env`` are injectable
    so tests need neither EDA tools nor a real clock.
    """

    language = VERILOG_LANGUAGE

    def __init__(
        self,
        options: VerilogRunnerOptions | None = None,
        *,
        process_runner: HostProcessRunner = run_owned_host_process,
        which: Which = shutil.which,
        clock_ns: Callable[[], int] = time.perf_counter_ns,
        host_env: Mapping[str, str] | None = None,
        external_command_policy: Mapping[str, object] | None = None,
        scratch_parent: Path | None = None,
        windows: bool | None = None,
    ) -> None:
        self.options = options or VerilogRunnerOptions()
        self._process_runner = process_runner
        self._which = which
        self._clock_ns = clock_ns
        self._host_env = dict(os.environ if host_env is None else host_env)
        self._policy = external_command_policy
        self._scratch_parent = scratch_parent
        self._windows = (os.name == "nt") if windows is None else windows

    # -- tool resolution ---------------------------------------------------

    def resolve_tools(self, env: Mapping[str, str]) -> tuple[str, dict[str, str], list[str]]:
        """Return ``(simulator, resolved paths, missing names)`` for the needed tools."""
        options = self.options
        path = env.get("PATH", "")

        def find(executable: str) -> str | None:
            return self._which(executable, path=path)

        resolved: dict[str, str] = {}
        missing: list[str] = []
        icarus = {"iverilog": options.iverilog_executable, "vvp": options.vvp_executable}
        verilator = {"verilator": options.verilator_executable}
        simulator = options.simulator
        if simulator == SIMULATOR_AUTO:
            found_icarus = {tool: find(exe) for tool, exe in icarus.items()}
            if all(found_icarus.values()):
                simulator = SIMULATOR_IVERILOG
            elif find(options.verilator_executable):
                simulator = SIMULATOR_VERILATOR
            else:
                simulator = SIMULATOR_IVERILOG
        wanted = icarus if simulator == SIMULATOR_IVERILOG else verilator
        for tool, executable in wanted.items():
            location = find(executable)
            if location is None:
                missing.append(_basename(executable))
            else:
                resolved[tool] = location
        if options.synthesis != SYNTHESIS_OFF:
            location = find(options.yosys_executable)
            if location is not None:
                resolved["yosys"] = location
            elif options.synthesis == SYNTHESIS_REQUIRED:
                missing.append(_basename(options.yosys_executable))
        return simulator, resolved, missing

    # -- helpers -----------------------------------------------------------

    def _scrubber(self, layout: VerilogLayout) -> Callable[[str], str]:
        replacements = sorted(
            {
                str(layout.workspace): "{workspace}",
                str(layout.build_dir): "{build}",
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
            return portable_placeholder_paths(text)

        return scrub

    def _record_argv(self, argv: Sequence[str], scrub: Callable[[str], str]) -> list[str]:
        if not argv:
            return []
        return [_basename(str(argv[0])), *(scrub(str(arg)) for arg in argv[1:])]

    def _bounded(self, text: str, scrub: Callable[[str], str]) -> str:
        text = scrub(redact_sensitive_text(_to_text(text)))
        limit = self.options.output_max_chars
        return text[:limit] if len(text) > limit else text

    def _tail_feedback(self, text: str, scrub: Callable[[str], str]) -> str:
        cleaned = scrub(redact_sensitive_text(_to_text(text))).strip()
        limit = self.options.max_feedback_chars
        if len(cleaned) > limit:
            cleaned = "..." + cleaned[-(limit - 3):]
        return cleaned

    def _launch(
        self,
        step: str,
        argv: list[str],
        cwd: Path,
        timeout: float,
        env: dict[str, str],
        result: VerilogRunResult,
        scrub: Callable[[str], str],
        *,
        cpu_time_sec: float | None = None,
    ) -> ProcessOutcome | None:
        blocked = authorize_host_command(argv, self._policy, env=env, which=self._which)
        if blocked is not None:
            result.status = VerilogRunStatus.COMMAND_BLOCKED
            result.detail = f"{step}: {blocked}"
            return None
        launch = list(argv)
        if cpu_time_sec is not None and not self._windows:
            launch = posix_rlimit_launch_args(
                launch, cpu_time_sec=cpu_time_sec, memory_bytes=None, python_executable=sys.executable
            )
        started = self._clock_ns()
        outcome = self._process_runner(launch, cwd, timeout, env)
        elapsed = max(0, int(self._clock_ns() - started))
        result.commands.append(
            VerilogCommandRecord(
                step=step,
                argv=self._record_argv(argv, scrub),
                returncode=outcome.returncode,
                timed_out=outcome.timed_out,
                elapsed_ns=elapsed,
            )
        )
        if outcome.spawn_error is not None:
            result.status = VerilogRunStatus.SPAWN_ERROR
            result.detail = f"{step}: {scrub(outcome.spawn_error)}"
            return None
        return outcome

    def _probe_version(
        self, tool: str, executable: str, cwd: Path, env: dict[str, str]
    ) -> ToolVersion:
        """Best effort: a failed or blocked probe records ``version=None``."""
        argv = version_probe_argv(tool, executable)
        if authorize_host_command(argv, self._policy, env=env, which=self._which) is not None:
            return ToolVersion(tool, _basename(executable), None, None)
        outcome = self._process_runner(argv, cwd, VERSION_PROBE_TIMEOUT_SEC, env)
        if outcome.spawn_error is not None or outcome.timed_out:
            return ToolVersion(tool, _basename(executable), None, None)
        return parse_tool_version(tool, f"{outcome.stdout}\n{outcome.stderr}", executable=executable)

    def _apply_diagnostics(
        self,
        result: VerilogRunResult,
        stream: str,
        tool: str,
        layout: VerilogLayout,
        scrub: Callable[[str], str],
    ) -> None:
        parsed = parse_verilog_diagnostics(
            stream,
            tool=tool,
            roots=(str(layout.workspace),),
            max_message_chars=self.options.max_message_chars,
            scrub=scrub,
        )
        result.diagnostics = result.diagnostics.merged(parsed)
        result.feedback = format_verilog_feedback(
            result.diagnostics,
            max_items=self.options.max_diagnostics,
            max_chars=self.options.max_feedback_chars,
            tool=tool,
        )

    # -- main entry --------------------------------------------------------

    def run(self, workspace: Path) -> VerilogRunResult:
        """Copy ``workspace`` into a fresh scratch dir, simulate, synthesize and score it."""
        options = self.options
        result = VerilogRunResult(status=VerilogRunStatus.OK, simulator=options.simulator)
        run_started = self._clock_ns()
        scratch = Path(
            tempfile.mkdtemp(
                prefix="libreevolve-verilog-",
                dir=None if self._scratch_parent is None else str(self._scratch_parent),
            )
        )
        try:
            layout = VerilogLayout.under(scratch)
            for directory in (layout.home, layout.build_dir):
                directory.mkdir(parents=True, exist_ok=True)
            env = build_verilog_env(layout, options, host_env=self._host_env, windows=self._windows)
            simulator, resolved, missing = self.resolve_tools(env)
            result.simulator = simulator
            if missing:
                names = ",".join(missing)
                result.status = VerilogRunStatus.TOOL_UNAVAILABLE
                result.detail = f"missing: {names}"
                result.feedback = f"Verilog tools unavailable ({names} not on PATH); candidate skipped."
                return result
            if options.synthesis == SYNTHESIS_OPTIONAL and "yosys" not in resolved:
                result.synthesis_skipped = "yosys_unavailable"
            _copy_workspace(Path(workspace), layout.workspace)
            scrub = self._scrubber(layout)
            if not (layout.workspace / options.testbench).is_file():
                result.status = VerilogRunStatus.COMPILE_FAILED
                result.detail = f"testbench {options.testbench} not found"
                result.feedback = result.detail
                return result
            sources = discover_sources(layout.workspace, options)
            result.sources = list(sources)
            absent = [src for src in sources if not (layout.workspace / src).is_file()]
            if absent:
                result.status = VerilogRunStatus.COMPILE_FAILED
                result.detail = f"source not found: {absent[0]}"
                result.feedback = result.detail
                return result
            if options.capture_versions:
                for tool in sorted(resolved):
                    result.tools.append(
                        self._probe_version(tool, resolved[tool], layout.workspace, env)
                    )
            if simulator == SIMULATOR_IVERILOG:
                ok = self._simulate_icarus(resolved, layout, sources, env, result, scrub)
            else:
                ok = self._simulate_verilator(resolved, layout, sources, env, result, scrub)
            if ok and "yosys" in resolved and options.synthesis != SYNTHESIS_OFF:
                ok = self._synthesize(resolved["yosys"], layout, sources, env, result, scrub)
            if ok:
                self._score(result)
            return result
        finally:
            result.elapsed_ns = max(0, int(self._clock_ns() - run_started))
            if not options.keep_scratch:
                shutil.rmtree(scratch, ignore_errors=True)

    def _compile_outcome(
        self,
        outcome: ProcessOutcome | None,
        tool: str,
        layout: VerilogLayout,
        result: VerilogRunResult,
        scrub: Callable[[str], str],
    ) -> bool:
        if outcome is None:
            return False
        self._apply_diagnostics(result, f"{outcome.stdout}\n{outcome.stderr}", tool, layout, scrub)
        if outcome.timed_out:
            result.status = VerilogRunStatus.COMPILE_TIMEOUT
            result.detail = f"{tool} exceeded {self.options.compile_timeout_sec:g}s"
            return False
        if outcome.returncode != 0:
            result.status = VerilogRunStatus.COMPILE_FAILED
            result.detail = f"{tool} exited {outcome.returncode}"
            if not result.diagnostics.error_count:
                result.feedback = self._tail_feedback(outcome.stderr or outcome.stdout, scrub)
            return False
        return True

    def _simulation_outcome(
        self,
        outcome: ProcessOutcome | None,
        result: VerilogRunResult,
        scrub: Callable[[str], str],
    ) -> bool:
        if outcome is None:
            return False
        result.stdout = self._bounded(outcome.stdout, scrub)
        result.stderr = self._bounded(outcome.stderr, scrub)
        if outcome.timed_out:
            result.status = VerilogRunStatus.SIM_TIMEOUT
            result.detail = f"simulation exceeded {self.options.sim_timeout_sec:g}s"
            result.feedback = (
                "Simulation timed out; make sure the testbench always reaches $finish."
            )
            return False
        report = parse_testbench_output(
            outcome.stdout, max_message_chars=self.options.max_message_chars, scrub=scrub
        )
        result.testbench = report
        if outcome.returncode != 0:
            result.status = VerilogRunStatus.SIM_FAILED
            result.detail = f"simulation exited {outcome.returncode}"
            result.feedback = self._tail_feedback(outcome.stderr or outcome.stdout, scrub)
            return False
        if not report.follows_convention:
            result.status = VerilogRunStatus.PARSE_ERROR
            result.detail = "testbench printed no PASS or FAIL line"
            result.feedback = (
                "Testbench output had no PASS/FAIL lines; print 'PASS' or 'FAIL: <why>' per check."
            )
            return False
        if not report.passed:
            result.status = VerilogRunStatus.SIM_FAILED
            result.detail = f"{report.failures} failed, {report.passes} passed"
            shown = report.first_failure or "FAIL"
            result.feedback = (
                f"Testbench: {report.failures} of {report.checks} checks failed; first: {shown}"
            )
            return False
        return True

    def _simulate_icarus(
        self,
        resolved: Mapping[str, str],
        layout: VerilogLayout,
        sources: Sequence[str],
        env: dict[str, str],
        result: VerilogRunResult,
        scrub: Callable[[str], str],
    ) -> bool:
        options = self.options
        compile_outcome = self._launch(
            "compile",
            build_iverilog_command(resolved["iverilog"], layout, options, sources),
            layout.workspace,
            options.compile_timeout_sec,
            env,
            result,
            scrub,
        )
        if not self._compile_outcome(compile_outcome, "iverilog", layout, result, scrub):
            return False
        if not layout.vvp_image.is_file():
            result.status = VerilogRunStatus.COMPILE_FAILED
            result.detail = "iverilog produced no vvp image"
            return False
        sim = self._launch(
            "simulate",
            build_vvp_command(resolved["vvp"], layout),
            layout.workspace,
            options.sim_timeout_sec,
            env,
            result,
            scrub,
            cpu_time_sec=options.sim_cpu_time_sec,
        )
        return self._simulation_outcome(sim, result, scrub)

    def _simulate_verilator(
        self,
        resolved: Mapping[str, str],
        layout: VerilogLayout,
        sources: Sequence[str],
        env: dict[str, str],
        result: VerilogRunResult,
        scrub: Callable[[str], str],
    ) -> bool:
        options = self.options
        compile_outcome = self._launch(
            "compile",
            build_verilator_command(resolved["verilator"], layout, options, sources),
            layout.workspace,
            options.compile_timeout_sec,
            env,
            result,
            scrub,
        )
        if not self._compile_outcome(compile_outcome, "verilator", layout, result, scrub):
            return False
        binary = verilator_binary_path(layout, options, windows=self._windows)
        if not binary.is_file():
            result.status = VerilogRunStatus.COMPILE_FAILED
            result.detail = "verilator produced no binary"
            return False
        sim = self._launch(
            "simulate",
            [str(binary)],
            layout.workspace,
            options.sim_timeout_sec,
            env,
            result,
            scrub,
            cpu_time_sec=options.sim_cpu_time_sec,
        )
        return self._simulation_outcome(sim, result, scrub)

    def _synthesize(
        self,
        yosys: str,
        layout: VerilogLayout,
        sources: Sequence[str],
        env: dict[str, str],
        result: VerilogRunResult,
        scrub: Callable[[str], str],
    ) -> bool:
        options = self.options
        version = next((tool.version for tool in result.tools if tool.tool == "yosys"), None)
        try:
            script = build_yosys_script(
                layout, options, sources, stat_json=_yosys_supports_stat_json(version)
            )
        except VerilogRunnerConfigError as exc:
            result.status = VerilogRunStatus.SYNTH_FAILED
            result.detail = str(exc)
            return False
        layout.yosys_script.write_text(script, encoding="utf-8")
        outcome = self._launch(
            "synthesize",
            build_yosys_command(yosys, layout),
            layout.workspace,
            options.synth_timeout_sec,
            env,
            result,
            scrub,
        )
        if outcome is None:
            return False
        if outcome.timed_out:
            result.status = VerilogRunStatus.SYNTH_TIMEOUT
            result.detail = f"yosys exceeded {options.synth_timeout_sec:g}s"
            return False
        if outcome.returncode != 0:
            self._apply_diagnostics(result, f"{outcome.stdout}\n{outcome.stderr}", "yosys", layout, scrub)
            result.status = VerilogRunStatus.SYNTH_FAILED
            result.detail = f"yosys exited {outcome.returncode}"
            if not result.feedback:
                result.feedback = self._tail_feedback(outcome.stderr or outcome.stdout, scrub)
            return False
        metrics = None
        if layout.stat_json.is_file():
            metrics = parse_yosys_stat_json(layout.stat_json.read_bytes(), top=options.synth_top)
        if metrics is None and layout.stat_text.is_file():
            metrics = parse_yosys_stat_text(layout.stat_text.read_bytes(), top=options.synth_top)
        if metrics is None:
            metrics = parse_yosys_stat_text(outcome.stdout, top=options.synth_top)
        if metrics is None:
            result.status = VerilogRunStatus.PARSE_ERROR
            result.detail = "no cell count in yosys stat output"
            return False
        ltp_source = (
            layout.ltp_text.read_bytes() if layout.ltp_text.is_file() else outcome.stdout
        )
        result.synthesis = metrics.with_ltp(parse_yosys_ltp(ltp_source))
        return True

    def _score(self, result: VerilogRunResult) -> None:
        metric = self.options.score_metric
        report = result.testbench
        assert report is not None
        if metric == SCORE_PASS_RATIO:
            result.score = report.passes / report.checks
            return
        if metric == SCORE_CYCLES:
            if report.cycles is None:
                result.status = VerilogRunStatus.PARSE_ERROR
                result.detail = "score_metric 'cycles' needs a CYCLES=<n> line"
                result.feedback = "Testbench printed no CYCLES=<n> line."
                return
            result.score = inverse_score(report.cycles)
            return
        synthesis = result.synthesis
        assert synthesis is not None
        if metric == SCORE_CELLS:
            result.score = inverse_score(synthesis.cells)
            return
        if synthesis.ltp_depth is None:
            result.status = VerilogRunStatus.PARSE_ERROR
            result.detail = "no ltp length in yosys output"
            return
        result.score = inverse_score(synthesis.ltp_depth)


def run_verilog_candidate(
    workspace: Path,
    options: VerilogRunnerOptions | None = None,
    **runner_kwargs: object,
) -> VerilogRunResult:
    """Convenience wrapper: ``VerilogRunner(options, **kwargs).run(workspace)``."""
    return VerilogRunner(options, **runner_kwargs).run(workspace)  # type: ignore[arg-type]


__all__ = [
    "FAILURE_REASON_BY_STATUS",
    "SynthesisMetrics",
    "TestbenchReport",
    "ToolVersion",
    "VERILOG_RUNNER_SCHEMA",
    "VerilogDiagnostic",
    "VerilogDiagnostics",
    "VerilogLayout",
    "VerilogRunResult",
    "VerilogRunStatus",
    "VerilogRunner",
    "VerilogRunnerConfigError",
    "VerilogRunnerOptions",
    "build_iverilog_command",
    "build_verilator_command",
    "build_verilog_env",
    "build_vvp_command",
    "build_yosys_command",
    "build_yosys_script",
    "discover_sources",
    "format_verilog_feedback",
    "parse_testbench_output",
    "parse_tool_version",
    "parse_verilog_diagnostics",
    "parse_yosys_ltp",
    "parse_yosys_stat_json",
    "parse_yosys_stat_text",
    "run_verilog_candidate",
]
