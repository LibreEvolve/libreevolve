"""Offline checks for the three bundled ``candidate_runner`` examples.

* ``candidate_runner_expression`` builds and runs on the host Python, so it is
  scored end to end through ``CascadeEvaluator`` on every platform.
* ``candidate_runner_c`` needs a host C compiler.  Load-time validation, the
  ``toolchain.lock`` hash gate and the validator contract are tested with
  injected fakes everywhere; a real compile runs only when ``clang``/``gcc``/``cc``
  is on ``PATH`` and is skipped with a reason otherwise.
* ``candidate_runner_python_oci`` needs a rootless Podman/Docker runtime and a
  pre-pulled digest-pinned image.  Fail-closed behaviour (no runtime, missing
  image, ``--pull=never``, ``--network=none``, no host fallback) is tested with
  fakes; the live container run is gated behind
  ``LIBREEVOLVE_RUN_OCI_FIXTURE=1``.  No test ever pulls an image.

Best-artifact export is checked too: a non-Python best is saved only as
``best_workspace/<primary_file>`` (no ``best.py``), and ``libreevolve run``
reports that path.

No model requests are made.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

import pytest
import yaml

from libreevolve.cli import _build_config
from libreevolve.core.best_artifacts import (
    attach_best_artifact_export,
    export_best_artifacts,
    writes_best_py,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.candidate_runner import (
    CandidateRunnerConfigError,
    CandidateRunnerExecutor,
    ProcessOutcome,
)
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.sandbox_oci import (
    OciCandidateRunner,
    OciRunResult,
    OciRuntime,
    OciRuntimeUnavailableError,
    OciSandboxConfig,
    build_oci_run_command,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import load_problem

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "libreevolve" / "problems" / "examples"
EXPRESSION = EXAMPLES / "candidate_runner_expression"
C_EXAMPLE = EXAMPLES / "candidate_runner_c"
OCI_EXAMPLE = EXAMPLES / "candidate_runner_python_oci"
RUNNER_EXAMPLES = (EXPRESSION, C_EXAMPLE, OCI_EXAMPLE)

OCI_IMAGE = (
    "docker.io/library/python@sha256:"
    "6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"  # pragma: allowlist secret
)
C_COMPILERS = ("clang", "gcc", "cc")


def _validator(problem_dir: Path):
    spec = importlib.util.spec_from_file_location(
        f"{problem_dir.name}_validate", problem_dir / "validate.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _raw_config(problem_dir: Path) -> dict:
    return yaml.safe_load((problem_dir / "config.yaml").read_text(encoding="utf-8"))


def _evaluator(problem_dir: Path, *, timeout_sec: float = 60.0):
    problem = load_problem(problem_dir)
    config = _build_config(problem, max_generations=1)
    config.validate()
    evaluator = CascadeEvaluator(
        problem,
        timeout_sec=timeout_sec,
        stages=config.eval_stages,
        validator_env_allowlist=config.validator_env_allowlist,
        validator_network_policy=config.validator_network_policy,
        candidate_language_runners=config.candidate_language_runners,
        candidate_build_systems=config.candidate_build_systems,
    )
    return problem, evaluator


def _seed(problem_dir: Path, **replace: str) -> CandidateWorkspace:
    workspace = load_problem(problem_dir).initial_workspaces[0]
    files = dict(workspace.files)
    files.update(replace)
    return CandidateWorkspace(files=files, primary_file=workspace.primary_file)


def _stage(problem_dir: Path) -> dict:
    return dict(_raw_config(problem_dir)["eval_stages"][0])


def _seed_lock_bytes(problem_dir: Path) -> bytes:
    # Seeds are read as text and materialized as UTF-8 with LF line endings,
    # so the pinned hash is over the LF form whatever the checkout uses.
    path = problem_dir / "initial_programs" / "seed_1" / "toolchain.lock"
    return path.read_bytes().replace(b"\r\n", b"\n")


# --- shared load-time checks ---------------------------------------------


@pytest.mark.parametrize("problem_dir", RUNNER_EXAMPLES, ids=lambda p: p.name)
def test_runner_example_loads_with_one_bound_candidate_runner_stage(problem_dir):
    problem = load_problem(problem_dir)
    assert problem.name == problem_dir.name
    assert problem.primary_metric == "score"
    assert problem.primary_bounds == (0.0, 1.0)
    assert len(problem.initial_workspaces) == 1
    (stage,) = problem.spec.candidate_runner_stages
    languages = [item["language"] for item in problem.candidate_language_runners]
    builds = [item["name"] for item in problem.candidate_build_systems]
    assert languages == [stage.language_runner]
    assert builds == [stage.build_system]
    assert problem.validate_path.is_file()
    config = _build_config(problem, max_generations=1)
    config.validate()
    assert config.initial_program_validity_policy == "alphaevolve_strict"
    assert config.validator_network_policy == "host"
    assert config.candidate_language_runners == problem.candidate_language_runners
    assert config.candidate_build_systems == problem.candidate_build_systems


@pytest.mark.parametrize("problem_dir", RUNNER_EXAMPLES, ids=lambda p: p.name)
def test_runner_example_rejects_unbound_or_undeclared_runner(problem_dir, tmp_path):
    copy = tmp_path / problem_dir.name
    shutil.copytree(problem_dir, copy)
    raw = _raw_config(copy)
    raw["eval_stages"][0]["language_runner"] = "not_declared"
    (copy / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(CandidateRunnerConfigError, match="unknown candidate language runner"):
        load_problem(copy)


@pytest.mark.parametrize("problem_dir", RUNNER_EXAMPLES, ids=lambda p: p.name)
def test_runner_example_refuses_denied_validator_network(problem_dir, tmp_path):
    copy = tmp_path / problem_dir.name
    shutil.copytree(problem_dir, copy)
    raw = _raw_config(copy)
    raw["validator_network_policy"] = "deny"
    (copy / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(CandidateRunnerConfigError, match="validator_network_policy='host'"):
        load_problem(copy)


_PRIVATE = [
    re.compile(r"/home/|/Users/|/private/|/var/folders/|[A-Za-z]:[\\/]"),
    re.compile(r"\.(?:local|internal|corp|lan)\b", re.IGNORECASE),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    # A compiler/runtime version string would make the lock machine-specific.
    re.compile(r"\b(?:gcc|clang|podman|docker)[ -]?(?:version )?\d+\.\d+", re.IGNORECASE),
]


@pytest.mark.parametrize("problem_dir", (C_EXAMPLE, OCI_EXAMPLE), ids=lambda p: p.name)
def test_toolchain_lock_is_portable_and_pinned_by_config(problem_dir):
    text = _seed_lock_bytes(problem_dir).decode("utf-8")
    for pattern in _PRIVATE:
        assert not pattern.search(text), pattern.pattern
    (build,) = load_problem(problem_dir).candidate_build_systems
    assert build["dependency_lock_sha256"] == {
        "toolchain.lock": hashlib.sha256(_seed_lock_bytes(problem_dir)).hexdigest()
    }
    assert "toolchain.lock" in build["build_files"]
    # Compiler identities are host-specific: they are recorded, never pinned.
    assert build["toolchain_executable_sha256"] is None
    assert build["toolchain_version_output_sha256"] is None


# --- candidate_runner_expression (runs everywhere) ----------------------


def test_expression_seed_scores_through_cascade_evaluator():
    problem, evaluator = _evaluator(EXPRESSION)
    result = evaluator.evaluate(problem.initial_workspaces[0], None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.fitness == pytest.approx(1.0 / 7.0)
    record = result.metadata["candidate_runner"]
    assert record["status"] == "completed"
    assert record["scorer_process_started"] is True
    assert record["execution_environment"] == {"type": "host_subprocess_v1"}
    assert record["runner"]["stdout"].strip() == "36"
    assert [artifact["path"] for artifact in record["artifacts"]] == ["build/program.expr"]
    # Declared templates only: no expanded host interpreter path.
    assert record["runner"]["command_template"][0] == "{python}"
    assert sys.executable not in json.dumps(record)


def test_expression_improved_candidate_scores_one_and_is_repeatable():
    _, evaluator = _evaluator(EXPRESSION)
    candidate = _seed(EXPRESSION, **{"solution.expr": "6 * 7\n"})
    first = evaluator.evaluate(candidate, None)
    second = evaluator.evaluate(candidate, None)
    assert first.is_valid and first.fitness == 1.0
    assert (second.fitness, second.metrics) == (first.fitness, first.metrics)


@pytest.mark.parametrize(
    "expression",
    ["6 *", "__import__('os').getcwd()", "open('solution.expr').read()"],
)
def test_expression_broken_or_builtin_using_candidates_never_score(expression):
    _, evaluator = _evaluator(EXPRESSION)
    result = evaluator.evaluate(_seed(EXPRESSION, **{"solution.expr": expression}), None)
    assert not result.is_valid
    assert result.error == "candidate_runner_run_failed"
    assert result.metadata["candidate_runner"]["scorer_process_started"] is False


def test_expression_non_finite_value_is_invalid():
    _, evaluator = _evaluator(EXPRESSION)
    result = evaluator.evaluate(_seed(EXPRESSION, **{"solution.expr": "1e308 * 10"}), None)
    assert not result.is_valid
    assert result.metrics["score"] == 0.0


def _completed_record(**overrides) -> dict:
    record = {
        "status": "completed",
        "language_runner": "expression",
        "build_system": "expression_copy",
        "execution_environment": {"type": "host_subprocess_v1"},
        "dependency_locks": [],
        "toolchain": None,
        "runner": {
            "returncode": 0, "timed_out": False, "stdout": "42\n", "stdout_truncated": False,
        },
    }
    record.update(overrides)
    return record


@pytest.mark.parametrize(
    ("overrides", "valid"),
    [
        ({}, True),
        ({"status": "failed"}, False),
        ({"language_runner": "c"}, False),
        ({"build_system": None}, False),
        ({"execution_environment": {"type": "oci_container_v1"}}, False),
        ({"runner": {"returncode": 1, "timed_out": False, "stdout": "42",
                     "stdout_truncated": False}}, False),
        ({"runner": {"returncode": 0, "timed_out": False, "stdout": "42",
                     "stdout_truncated": True}}, False),
        ({"runner": {"returncode": 0, "timed_out": False, "stdout": "forty-two",
                     "stdout_truncated": False}}, False),
    ],
)
def test_expression_validator_requires_a_completed_host_record(overrides, valid):
    metrics = _validator(EXPRESSION).evaluate(
        "", "", {"candidate_runner": _completed_record(**overrides)}
    )
    assert metrics["is_valid"] is valid
    assert metrics["score"] == (1.0 if valid else 0.0)
    assert _validator(EXPRESSION).evaluate("", "", {})["is_valid"] is False


# --- candidate_runner_c --------------------------------------------------


class _FakeCompilerHost:
    """Host process runner standing in for a C compiler and its program."""

    def __init__(self, program_output: str = "36\n") -> None:
        self.calls: list[list[str]] = []
        self.program_output = program_output

    def which(self, name, path=None):
        return f"/fake/bin/{name}" if name == "gcc" else None

    def __call__(self, argv, cwd, timeout_sec, env):
        self.calls.append(list(argv))
        if argv[-1] == "--version":
            return ProcessOutcome(0, "fake-cc\n", "")
        if "solution.c" in argv:
            (Path(cwd) / "program.exe").write_bytes(b"\x7fELF fake")
            return ProcessOutcome(0, "", "")
        return ProcessOutcome(0, self.program_output, "")


def _c_executor(host: _FakeCompilerHost) -> CandidateRunnerExecutor:
    problem = load_problem(C_EXAMPLE)
    return CandidateRunnerExecutor(
        problem.candidate_language_runners,
        problem.candidate_build_systems,
        host_process_runner=host,
        which=host.which,
    )


@pytest.fixture
def _hashable_fake_gcc(monkeypatch):
    # The executor hashes the resolved compiler; give the fake path real bytes.
    from libreevolve.core import candidate_runner

    real = candidate_runner._file_sha256
    monkeypatch.setattr(
        candidate_runner,
        "_file_sha256",
        lambda path: "0" * 64 if "fake" in Path(path).parts else real(path),
    )


def test_c_validator_contract_with_injected_compiler(tmp_path, _hashable_fake_gcc):
    host = _FakeCompilerHost()
    record = _c_executor(host).execute(
        _seed(C_EXAMPLE), _stage(C_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={}
    )
    assert record.ok, record.failure_detail
    data = record.to_dict()
    assert data["dependency_locks"][0]["status"] == "match"
    assert data["toolchain"]["selected"]["executable_basename"] == "gcc"
    assert [call[0] for call in host.calls] == ["/fake/bin/gcc"] * 2 + [
        str(tmp_path / "candidate") + "/program.exe"
    ]
    metrics = _validator(C_EXAMPLE).evaluate("", "", {"candidate_runner": data})
    assert metrics == {"score": pytest.approx(1.0 / 7.0), "is_valid": True}

    tampered = dict(data, dependency_locks=[dict(data["dependency_locks"][0], status="mismatch")])
    assert _validator(C_EXAMPLE).evaluate("", "", {"candidate_runner": tampered}) == {
        "score": 0.0, "is_valid": False,
    }
    no_toolchain = dict(data, toolchain={"selected": None, "attempts": []})
    assert _validator(C_EXAMPLE).evaluate("", "", {"candidate_runner": no_toolchain})[
        "is_valid"
    ] is False


def test_c_edited_toolchain_lock_fails_before_any_compiler_runs(tmp_path):
    host = _FakeCompilerHost()
    record = _c_executor(host).execute(
        _seed(C_EXAMPLE, **{"toolchain.lock": "schema=tampered\n"}),
        _stage(C_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={},
    )
    assert record.failure_reason == "candidate_runner_lock_mismatch"
    assert record.dependency_locks[0]["status"] == "mismatch"
    assert host.calls == []


def test_c_missing_toolchain_lock_fails_closed(tmp_path):
    host = _FakeCompilerHost()
    workspace = CandidateWorkspace(
        files={"solution.c": _seed(C_EXAMPLE).files["solution.c"]}, primary_file="solution.c"
    )
    record = _c_executor(host).execute(
        workspace, _stage(C_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={}
    )
    assert record.failure_reason == "candidate_runner_workspace_mismatch"
    assert host.calls == []


def test_c_without_any_compiler_fails_closed_through_cascade_evaluator(tmp_path, monkeypatch):
    # PATH (the only forwarded variable) points at an empty directory, so no
    # compiler resolves on any platform; the scorer must never start.
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    problem, evaluator = _evaluator(C_EXAMPLE)
    result = evaluator.evaluate(problem.initial_workspaces[0], None)
    assert not result.is_valid
    assert result.error == "candidate_runner_toolchain_unavailable"
    record = result.metadata["candidate_runner"]
    assert record["scorer_process_started"] is False
    assert record["build"] is None and record["runner"] is None
    assert [a["status"] for a in record["toolchain"]["attempts"]] == ["not_found"] * 3


def _host_c_compiler() -> str | None:
    for name in C_COMPILERS:
        if shutil.which(name):
            return name
    return None


@pytest.mark.skipif(
    _host_c_compiler() is None,
    reason="no host C compiler (clang/gcc/cc) on PATH; compile path not exercised",
)
@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows compilers need MSVC/MinGW environment setup that the "
    "PATH/TMPDIR-only validator environment does not forward",
)
def test_c_seed_compiles_runs_and_scores_with_host_compiler():
    problem, evaluator = _evaluator(C_EXAMPLE)
    result = evaluator.evaluate(problem.initial_workspaces[0], None)
    assert result.is_valid, (result.error, result.metadata.get("candidate_runner"))
    assert result.fitness == pytest.approx(1.0 / 7.0)
    record = result.metadata["candidate_runner"]
    assert record["toolchain"]["selected"]["candidate"] in C_COMPILERS
    assert [a["path"] for a in record["artifacts"]] == ["program.exe"]

    improved = _seed(
        C_EXAMPLE,
        **{"solution.c": problem.initial_workspaces[0].files["solution.c"].replace("36", "42")},
    )
    assert evaluator.evaluate(improved, None).fitness == 1.0
    broken = _seed(C_EXAMPLE, **{"solution.c": "int main(void) { return }\n"})
    failed = evaluator.evaluate(broken, None)
    assert failed.error == "candidate_runner_build_failed"


# --- candidate_runner_python_oci -----------------------------------------


def test_oci_environment_is_digest_pinned_offline_and_read_only():
    (build,) = load_problem(OCI_EXAMPLE).candidate_build_systems
    environment = build["execution_environment"]
    assert environment["type"] == "oci_container_v1"
    assert environment["image"] == OCI_IMAGE
    assert environment["pull_policy"] == "never"
    assert environment["network"] == "none"
    assert environment["read_only_rootfs"] is True
    assert environment["require_rootless"] is True
    assert environment["runtime_candidates"] == ["podman", "docker"]
    lock = _seed_lock_bytes(OCI_EXAMPLE).decode("utf-8")
    assert f"image={OCI_IMAGE}\n" in lock
    assert "pull_policy=never\n" in lock and "network=none\n" in lock


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("pull_policy", "if_missing", "pull_policy must be 'never'"),
        ("pull_policy", "always", "pull_policy must be 'never'"),
        ("network", "bridge", "network must be 'none'"),
        ("image", "docker.io/library/python:3.12-alpine", "immutable OCI image reference"),
        ("read_only_rootfs", False, "read_only_rootfs must be true"),
        ("require_rootless", False, "require_rootless must be true"),
    ],
)
def test_oci_example_rejects_pulling_networked_or_mutable_variants(
    tmp_path, key, value, message
):
    copy = tmp_path / OCI_EXAMPLE.name
    shutil.copytree(OCI_EXAMPLE, copy)
    raw = _raw_config(copy)
    raw["candidate_build_systems"][0]["execution_environment"][key] = value
    (copy / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(CandidateRunnerConfigError, match=re.escape(message)):
        load_problem(copy)


def test_oci_run_command_never_pulls_and_disables_network(tmp_path):
    (build,) = load_problem(OCI_EXAMPLE).candidate_build_systems
    environment = build["execution_environment"]
    config = OciSandboxConfig(
        image=environment["image"],
        runtime="podman",
        memory_limit_mb=environment["memory_mb"],
        cpu_quota=environment["cpus"],
        pids_limit=environment["pids_limit"],
        tmpfs_size_mb=environment["tmpfs_mb"],
    )
    argv = build_oci_run_command(
        config,
        OciRuntime(name="podman", executable="podman", rootless=True),
        workspace_dir=tmp_path,
        command=["python", "-I", "-B", "/workspace/solution.py"],
        container_name="libreevolve-example",
    )
    assert "--pull=never" in argv
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert not any(arg.startswith("--pull=") and arg != "--pull=never" for arg in argv)
    assert environment["image"] in argv


def test_oci_without_runtime_fails_closed_through_cascade_evaluator(monkeypatch):
    def unavailable(self):
        raise OciRuntimeUnavailableError(f"{self.config.runtime}: not installed (test)")

    def never_run(self, *args, **kwargs):
        raise AssertionError("no container may start without a runtime")

    monkeypatch.setattr(OciCandidateRunner, "runtime", unavailable)
    monkeypatch.setattr(OciCandidateRunner, "run", never_run)
    problem, evaluator = _evaluator(OCI_EXAMPLE)
    result = evaluator.evaluate(problem.initial_workspaces[0], None)
    assert not result.is_valid
    assert result.error == "candidate_runner_oci_runtime_unavailable"
    record = result.metadata["candidate_runner"]
    assert record["execution_environment"]["type"] == "oci_container_v1"
    assert record["scorer_process_started"] is False
    assert record["toolchain"] is None and record["build"] is None and record["runner"] is None
    assert "refusing host fallback" in record["failure_detail"]


class _FakeOci(OciCandidateRunner):
    """Container runner fake: never launches a process, never pulls."""

    def __init__(self, config, calls, *, image_present: bool, output: str = "36\n") -> None:
        super().__init__(config, run_process=self._never)
        self.calls = calls
        self.image_present = image_present
        self.output = output

    @staticmethod
    def _never(*args, **kwargs):
        raise AssertionError("fake runner must not launch processes")

    def runtime(self):
        return OciRuntime(name=self.config.runtime, executable=self.config.runtime,
                          rootless=True, version="fake")

    def run(self, workspace_dir, command, *, timeout_sec, stdin_text=None):
        self.calls.append((self.config.image, self.config.workspace_writable, list(command)))
        if not self.image_present:
            # What podman/docker report for a missing image under --pull=never.
            return OciRunResult(125, "", "image not known\n", tuple(command), "c")
        if command[-1] == "--version":
            return OciRunResult(0, "Python 3.12\n", "", tuple(command), "c")
        if "py_compile" in command:
            cache = Path(workspace_dir) / "__pycache__"
            cache.mkdir(exist_ok=True)
            (cache / "solution.cpython-312.pyc").write_bytes(b"pyc")
            return OciRunResult(0, "", "", tuple(command), "c")
        return OciRunResult(0, self.output, "", tuple(command), "c")


def _oci_executor(
    calls, *, image_present: bool, output: str = "36\n"
) -> CandidateRunnerExecutor:
    problem = load_problem(OCI_EXAMPLE)

    def host(*args):
        raise AssertionError("the OCI example must never fall back to host execution")

    return CandidateRunnerExecutor(
        problem.candidate_language_runners,
        problem.candidate_build_systems,
        host_process_runner=host,
        oci_runner_factory=lambda config: _FakeOci(
            config, calls, image_present=image_present, output=output
        ),
    )


def test_oci_validator_contract_with_injected_runtime(tmp_path):
    calls: list = []
    record = _oci_executor(calls, image_present=True).execute(
        _seed(OCI_EXAMPLE), _stage(OCI_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={}
    )
    assert record.ok, record.failure_detail
    assert {image for image, _, _ in calls} == {OCI_IMAGE}
    # Build is the only writable step; the runner sees a read-only workspace.
    assert [writable for _, writable, _ in calls] == [False, True, False]
    assert calls[-1][2] == ["python", "-I", "-B", "/workspace/solution.py"]
    data = record.to_dict()
    metrics = _validator(OCI_EXAMPLE).evaluate("", "", {"candidate_runner": data})
    assert metrics == {"score": pytest.approx(1.0 / 7.0), "is_valid": True}

    for env_overrides in (
        {"type": "host_subprocess_v1"},
        {"network": "bridge"},
        {"pull_policy": "missing"},
        {"image": "docker.io/library/python:3.12"},
    ):
        tampered = dict(
            data, execution_environment=dict(data["execution_environment"], **env_overrides)
        )
        assert _validator(OCI_EXAMPLE).evaluate("", "", {"candidate_runner": tampered}) == {
            "score": 0.0, "is_valid": False,
        }, env_overrides


def test_oci_missing_local_image_fails_closed_without_pulling(tmp_path):
    calls: list = []
    record = _oci_executor(calls, image_present=False).execute(
        _seed(OCI_EXAMPLE), _stage(OCI_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={}
    )
    assert record.failure_reason == "candidate_runner_toolchain_unavailable"
    assert record.toolchain["attempts"][0]["status"] == "probe_failed"
    assert record.build is None and record.runner is None
    # Only the version probe was attempted, inside the container.
    assert [command[-1] for _, _, command in calls] == ["--version"]


def test_oci_edited_toolchain_lock_fails_before_any_container(tmp_path):
    calls: list = []
    record = _oci_executor(calls, image_present=True).execute(
        _seed(OCI_EXAMPLE, **{"toolchain.lock": "image=docker.io/library/python:latest\n"}),
        _stage(OCI_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={},
    )
    assert record.failure_reason == "candidate_runner_lock_mismatch"
    assert calls == []


@pytest.mark.skipif(
    os.environ.get("LIBREEVOLVE_RUN_OCI_FIXTURE") != "1",
    reason="live OCI run needs LIBREEVOLVE_RUN_OCI_FIXTURE=1, a rootless runtime "
    "and the digest-pinned image pre-pulled (tests never pull)",
)
def test_oci_seed_scores_in_live_container():
    if not (shutil.which("podman") or shutil.which("docker")):
        pytest.skip("LIBREEVOLVE_RUN_OCI_FIXTURE=1 but neither podman nor docker is on PATH")
    problem, evaluator = _evaluator(OCI_EXAMPLE, timeout_sec=120)
    result = evaluator.evaluate(problem.initial_workspaces[0], None)
    record = result.metadata["candidate_runner"]
    assert record["execution_environment"]["type"] == "oci_container_v1"
    assert result.is_valid, (result.error, record.get("failure_detail"))
    assert result.fitness == pytest.approx(1.0 / 7.0)


# --- best-artifact export follows the entrypoint's language ---------------


def _best_program(problem_dir: Path, fitness: float = 0.5) -> Program:
    workspace = load_problem(problem_dir).initial_workspaces[0]
    return Program(
        code=workspace.code,
        files=dict(workspace.files),
        primary_file=workspace.primary_file,
        fitness=fitness,
    )


def test_writes_best_py_only_for_python_entrypoints():
    assert writes_best_py("main.py") and writes_best_py("pkg/Seed.PY")
    for primary in ("solution.c", "solution.expr", "main.py.c", "README", None):
        assert not writes_best_py(primary)


@pytest.mark.parametrize("problem_dir", (C_EXAMPLE, EXPRESSION), ids=lambda p: p.name)
def test_non_python_best_is_saved_only_under_its_own_filename(problem_dir, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    # A stale Python export from an earlier best must not survive either.
    (run_dir / "best.py").write_text("print('stale')\n", encoding="utf-8")
    program = _best_program(problem_dir)
    record = export_best_artifacts(program, run_dir)
    assert record["status"] == "completed"
    assert not (run_dir / "best.py").exists()
    assert record["paths"]["best.py"]["kind"] == "missing"
    assert record["paths"]["best.py"]["exists"] is False
    saved = run_dir / "best_workspace" / program.primary_file
    assert saved.read_text(encoding="utf-8") == program.code
    assert sorted(p.name for p in run_dir.iterdir()) == ["best_workspace"]


def test_python_oci_best_still_writes_best_py(tmp_path):
    program = _best_program(OCI_EXAMPLE)
    record = export_best_artifacts(program, tmp_path / "run")
    assert record["paths"]["best.py"]["kind"] == "file"
    assert (tmp_path / "run" / "best.py").read_text(encoding="utf-8") == program.code


@pytest.mark.parametrize("problem_dir", (C_EXAMPLE, EXPRESSION), ids=lambda p: p.name)
def test_cli_run_reports_the_non_python_entrypoint_path(problem_dir, tmp_path, monkeypatch):
    from click.testing import CliRunner

    import libreevolve.cli as cli_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "_preflight_llm_backends_if_needed", lambda *a: None)
    monkeypatch.setattr(cli_module, "_prepare_run_dir_for_cli", lambda *a: None)

    def fake_evolve(problem, config):
        # No model or candidate execution: export a best program the way the
        # loop does and record it in the manifest.
        run_dir = Path(config.log_dir) / config.problem_name
        run_dir.mkdir(parents=True)
        program = _best_program(problem_dir)
        runtime: dict = {"artifacts": {}}
        attach_best_artifact_export(runtime, export_best_artifacts(program, run_dir))
        (run_dir / "manifest.json").write_text(json.dumps({"runtime": runtime}), encoding="utf-8")
        return program

    monkeypatch.setattr(cli_module, "evolve", fake_evolve)
    result = CliRunner().invoke(
        cli_module.cli, ["run", str(problem_dir), "--run-name", "lang", "-g", "1"]
    )
    assert result.exit_code == 0, result.output
    primary = load_problem(problem_dir).initial_workspaces[0].primary_file
    run_dir = Path("runs") / "lang"
    expected = run_dir / "best_workspace" / primary
    assert f"Best program saved to: {expected}" in result.output
    assert "best.py" not in result.output
    assert not (tmp_path / run_dir / "best.py").exists()
    assert (tmp_path / expected).is_file()


# --- huge but finite outputs score exactly, never overflow ----------------

NINES_310 = "9" * 310


def _c_record(tmp_path: Path, output: str) -> dict:
    record = _c_executor(_FakeCompilerHost(output)).execute(
        _seed(C_EXAMPLE), _stage(C_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={}
    )
    assert record.ok, record.failure_detail
    return record.to_dict()


def _oci_record(tmp_path: Path, output: str) -> dict:
    record = _oci_executor([], image_present=True, output=output).execute(
        _seed(OCI_EXAMPLE), _stage(OCI_EXAMPLE), tmp_path / "candidate", timeout_sec=30, env={}
    )
    assert record.ok, record.failure_detail
    return record.to_dict()


_INTEGER_CASES = [
    ("36\n", pytest.approx(1.0 / 7.0), True),
    ("42", 1.0, True),
    ("+42\n", 1.0, True),
    (NINES_310 + "\n", pytest.approx(1e-310, rel=1e-9), True),
    ("-" + NINES_310, pytest.approx(1e-310, rel=1e-9), True),
    # Far below the smallest float: a valid candidate whose score rounds to 0.
    ("9" * 5000, 0.0, True),
    ("", 0.0, False),
    ("forty-two", 0.0, False),
    ("42.0", 0.0, False),
    ("4.2e1", 0.0, False),
    ("nan", 0.0, False),
    ("inf", 0.0, False),
    ("-Infinity", 0.0, False),
    ("0x2a", 0.0, False),
    ("1_000", 0.0, False),
    ("42 43", 0.0, False),
]


@pytest.mark.parametrize(("output", "score", "valid"), _INTEGER_CASES)
@pytest.mark.parametrize("problem_dir", (C_EXAMPLE, OCI_EXAMPLE), ids=lambda p: p.name)
def test_integer_validators_score_huge_outputs_exactly(
    problem_dir, output, score, valid, tmp_path, _hashable_fake_gcc
):
    build = _c_record if problem_dir == C_EXAMPLE else _oci_record
    metrics = _validator(problem_dir).evaluate(
        "", "", {"candidate_runner": build(tmp_path, output)}
    )
    assert metrics == {"score": score, "is_valid": valid}


@pytest.mark.parametrize("problem_dir", (C_EXAMPLE, OCI_EXAMPLE), ids=lambda p: p.name)
def test_integer_validators_reject_truncated_output(problem_dir, tmp_path, _hashable_fake_gcc):
    build = _c_record if problem_dir == C_EXAMPLE else _oci_record
    data = build(tmp_path, "42\n")
    data["runner"] = dict(data["runner"], stdout_truncated=True)
    assert _validator(problem_dir).evaluate("", "", {"candidate_runner": data}) == {
        "score": 0.0, "is_valid": False,
    }


@pytest.mark.parametrize(
    ("output", "score", "valid"),
    [
        (NINES_310, pytest.approx(1e-310, rel=1e-9), True),
        (NINES_310 + ".5", pytest.approx(1e-310, rel=1e-9), True),
        ("1e400", 0.0, True),
        ("1e999999999", 0.0, True),
        ("42.0", 1.0, True),
        ("4.2e1", 1.0, True),
        ("nan", 0.0, False),
        ("inf", 0.0, False),
        ("-inf", 0.0, False),
        ("Infinity", 0.0, False),
        ("", 0.0, False),
        (".", 0.0, False),
        ("1e", 0.0, False),
        ("(42+0j)", 0.0, False),
    ],
)
def test_expression_validator_scores_huge_outputs_exactly(output, score, valid):
    runner = {"returncode": 0, "timed_out": False, "stdout": output, "stdout_truncated": False}
    metrics = _validator(EXPRESSION).evaluate(
        "", "", {"candidate_runner": _completed_record(runner=runner)}
    )
    assert metrics == {"score": score, "is_valid": valid}


def test_expression_huge_integer_scores_through_cascade_evaluator():
    _, evaluator = _evaluator(EXPRESSION)
    result = evaluator.evaluate(_seed(EXPRESSION, **{"solution.expr": "10**310 - 1"}), None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.error is None
    assert result.fitness == pytest.approx(1e-310, rel=1e-9)
