"""Internal Icarus simulation runner.

The trusted testbench must print exactly one newline-terminated line of the form
``LIBREEVOLVE_RESULT pass=N fail=N cycles=N``. At least one vector must be
reported and cycles must be positive. Other output is ignored for parsing.
Candidate and testbench files are supplied separately as relative-path to text
mappings. This local subprocess workspace is not a security sandbox; only use
trusted inputs and a trusted toolchain. No synthesis or scoring is performed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile

from libreevolve.core.candidate_runner import (
    HostProcessRunner,
    authorize_host_command,
    run_owned_host_process,
)
from libreevolve.core.redaction import redact_sensitive_text


class VerilogStatus(str, Enum):
    OK = "ok"
    TOOLCHAIN_UNAVAILABLE = "toolchain_unavailable"
    COMMAND_BLOCKED = "command_blocked"
    COMPILE_FAILED = "compile_failed"
    COMPILE_TIMEOUT = "compile_timeout"
    SIMULATION_FAILED = "simulation_failed"
    SIMULATION_TIMEOUT = "simulation_timeout"
    MALFORMED_OUTPUT = "malformed_output"
    VECTORS_FAILED = "vectors_failed"
    SPAWN_ERROR = "spawn_error"


@dataclass(frozen=True)
class VerilogRunnerOptions:
    compile_timeout_sec: float = 30.0
    simulation_timeout_sec: float = 30.0

    def __post_init__(self) -> None:
        for value in (self.compile_timeout_sec, self.simulation_timeout_sec):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or not 0 < value <= 86400):
                raise ValueError("timeouts must be finite numbers in (0, 86400]")


@dataclass
class VerilogResult:
    status: VerilogStatus
    tools: dict[str, str] = field(default_factory=dict)
    passed: int | None = None
    failed: int | None = None
    cycles: int | None = None
    diagnostic: str = ""


_RECORD = re.compile(r"LIBREEVOLVE_RESULT pass=([0-9]{1,18}) fail=([0-9]{1,18}) cycles=([0-9]{1,18})\n")
_PATH = re.compile(r"(?:[A-Za-z]:)?[/\\][^\s:]+")
_SAFE_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _validate(files: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(files, Mapping) or not files:
        raise ValueError("files must be a nonempty mapping")
    result = {}
    for name, content in files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            raise ValueError("file paths and content must be strings")
        parts = name.split("/")
        if any(not _SAFE_FILE.fullmatch(part) or part in (".", "..") for part in parts):
            raise ValueError("file paths must be safe relative POSIX paths")
        result[name] = content
    if not any(name.endswith((".v", ".sv")) for name in result):
        raise ValueError("at least one Verilog source is required")
    return result


def _diagnostic(text: str) -> str:
    text = redact_sensitive_text(text)
    text = _PATH.sub("<path>", text)
    return "".join(c if c.isprintable() or c == '\n' else '?' for c in text).strip()[:500]


def _parse(output: str) -> tuple[int, int, int] | None:
    # Count markers even on malformed lines, so a contradictory record cannot
    # be hidden alongside an otherwise valid one.
    if output.count("LIBREEVOLVE_RESULT") != 1:
        return None
    records = [line for line in output.splitlines(keepends=True) if "LIBREEVOLVE_RESULT" in line]
    match = _RECORD.fullmatch(records[0]) if records else None
    if not match:
        return None
    passed, failed, cycles = map(int, match.groups())
    if passed + failed == 0 or cycles == 0:
        return None
    return passed, failed, cycles


class VerilogRunner:
    """Compile and simulate one candidate with an independently supplied bench."""

    def __init__(self, options: VerilogRunnerOptions | None = None, *,
                 process_runner: HostProcessRunner = run_owned_host_process,
                 which: Callable[..., str | None] = shutil.which,
                 external_command_policy: Mapping[str, object] | None = None,
                 scratch_parent: Path | None = None,
                 host_env: Mapping[str, str] | None = None) -> None:
        self.options = options or VerilogRunnerOptions()
        self._process = process_runner
        self._which = which
        self._policy = dict(external_command_policy or {})
        self._scratch_parent = scratch_parent
        self._host_env = dict(os.environ if host_env is None else host_env)

    def run(self, candidate_files: Mapping[str, str], testbench_files: Mapping[str, str]) -> VerilogResult:
        candidate = _validate(candidate_files)
        bench = _validate(testbench_files)
        env = {key: self._host_env[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT")
               if key in self._host_env}
        compiler = self._which("iverilog", path=env.get("PATH") or os.defpath)
        simulator = self._which("vvp", path=env.get("PATH") or os.defpath)
        result = VerilogResult(VerilogStatus.TOOLCHAIN_UNAVAILABLE,
                               tools={key: PurePosixPath(value.replace('\\', '/')).name
                                      for key, value in (("compiler", compiler), ("simulator", simulator))
                                      if value is not None})
        if compiler is None or simulator is None:
            return result
        with tempfile.TemporaryDirectory(prefix="libreevolve-verilog-", dir=self._scratch_parent) as temp:
            root = Path(temp)
            env["HOME"] = str(root)
            for folder, files in (("candidate", candidate), ("testbench", bench)):
                for name, content in files.items():
                    path = root / folder / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
            sources = [f"{folder}/{name}" for folder, files in (("candidate", candidate), ("testbench", bench))
                       for name in sorted(files) if name.endswith((".v", ".sv"))]
            commands = [([compiler, "-g2012", "-I", "candidate", "-I", "testbench", "-o", "simulation.vvp", *sources],
                         self.options.compile_timeout_sec),
                        ([simulator, "simulation.vvp"], self.options.simulation_timeout_sec)]
            for index, (argv, timeout) in enumerate(commands):
                blocked = authorize_host_command(argv, self._policy, env=env, which=self._which)
                if blocked:
                    result.status = VerilogStatus.COMMAND_BLOCKED
                    result.diagnostic = blocked
                    return result
                child_timeout = self._policy.get("child_timeout_sec")
                if isinstance(child_timeout, (int, float)) and not isinstance(child_timeout, bool) and 0 < child_timeout < timeout:
                    timeout = child_timeout
                outcome = self._process(argv, root, timeout, env)
                result.diagnostic = _diagnostic(outcome.stderr or (outcome.stdout if index == 0 else ""))
                if outcome.spawn_error:
                    result.status = VerilogStatus.SPAWN_ERROR
                    result.diagnostic = _diagnostic(outcome.spawn_error)
                    return result
                if outcome.timed_out:
                    result.status = VerilogStatus.COMPILE_TIMEOUT if index == 0 else VerilogStatus.SIMULATION_TIMEOUT
                    return result
                if outcome.limit_reason or outcome.returncode != 0:
                    result.status = VerilogStatus.COMPILE_FAILED if index == 0 else VerilogStatus.SIMULATION_FAILED
                    return result
                if index == 1:
                    parsed = _parse(outcome.stdout)
                    if parsed is None:
                        result.status = VerilogStatus.MALFORMED_OUTPUT
                    else:
                        result.passed, result.failed, result.cycles = parsed
                        result.status = VerilogStatus.VECTORS_FAILED if result.failed else VerilogStatus.OK
            return result
