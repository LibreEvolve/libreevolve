"""Offline tests for the strict untrusted evaluator boundary (#317).

A missing container runtime is simulated with injected ``which`` and
``run_process`` fakes; no container engine, network or model call is used.
Host-subprocess launch points are patched to fail the test if reached, so
"no host fallback" is checked directly rather than inferred.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

import libreevolve.core.evaluator as evaluator_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluation_operation import evaluator_contract_sha256
from libreevolve.core.evaluator import (
    UNTRUSTED_BOUNDARY_ERROR,
    UNTRUSTED_BOUNDARY_REASONS,
    UNTRUSTED_EVALUATOR_BOUNDARY_SCHEMA,
    CascadeEvaluator,
    UntrustedBoundaryError,
    UntrustedEvaluatorBoundary,
    check_untrusted_oci_launch,
)
from libreevolve.core.sandbox_oci import (
    OciCandidateRunner,
    OciRuntime,
    OciSandboxConfig,
    build_oci_run_command,
)
from libreevolve.problems.loader import Problem

DIGEST = "sha256:" + "b" * 64
IMAGE = f"docker.io/library/python:3.12-slim@{DIGEST}"
VALIDATOR = (
    "def evaluate(code):\n"
    "    return {'score': 0.5, 'is_valid': True}\n"
)


def fake_exe(name: str) -> str:
    return os.path.abspath(os.path.join(os.sep, "usr", "bin", name))


PODMAN = OciRuntime(name="podman", executable=fake_exe("podman"), rootless=True, version="podman 5")


class FakeRuntimeCli:
    """Answers like podman would and records every call."""

    def __init__(self, *, rootless_output: str = "true") -> None:
        self.calls: list[list[str]] = []
        self.rootless_output = rootless_output

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, stdout="podman version 5.0\n", stderr="")
        if argv[1] == "info":
            return subprocess.CompletedProcess(argv, 0, stdout=self.rootless_output + "\n", stderr="")
        if argv[1] == "run":
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
        raise AssertionError(f"unexpected CLI call {argv}")

    @property
    def run_calls(self) -> list[list[str]]:
        return [call for call in self.calls if call[1] == "run"]


def _no_runtime(_name: str) -> None:
    return None


def _never_run(*_args, **_kwargs):
    raise AssertionError("no process may be started when the runtime is missing")


def _config(**overrides) -> OciSandboxConfig:
    return OciSandboxConfig(image=IMAGE, runtime="podman", **overrides)


def _missing_runtime_runner(**overrides) -> OciCandidateRunner:
    return OciCandidateRunner(_config(**overrides), which=_no_runtime, run_process=_never_run)


def _problem(problem_dir: Path) -> Problem:
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(VALIDATOR, encoding="utf-8")
    return Problem(
        name="untrusted-boundary",
        task_description="untrusted boundary fixture",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=[],
        problem_dir=problem_dir,
    )


def _workspace() -> CandidateWorkspace:
    return CandidateWorkspace.from_code("x = 1\n")


@pytest.fixture
def forbid_host_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the evaluator starts any host validator subprocess."""

    def _host_spawn(*_args, **_kwargs):
        raise AssertionError("strict untrusted mode fell back to a host subprocess")

    monkeypatch.setattr(evaluator_module, "_run_validator_process", _host_spawn)
    monkeypatch.setattr(evaluator_module, "preflight_evaluator_contracts", _host_spawn)
    monkeypatch.setattr(evaluator_module.subprocess, "Popen", _host_spawn)


def _strict_evaluator(tmp_path: Path, runner: OciCandidateRunner, **kwargs) -> CascadeEvaluator:
    return CascadeEvaluator(
        _problem(tmp_path / "problem"),
        timeout_sec=10.0,
        validator_network_policy="deny",
        execution_boundary=UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=runner),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Fail closed on a missing isolated runtime
# ---------------------------------------------------------------------------


def test_missing_runtime_fails_closed_without_host_fallback(
    tmp_path: Path, forbid_host_spawn: None
) -> None:
    evaluator = _strict_evaluator(tmp_path, _missing_runtime_runner())

    result = evaluator.evaluate(_workspace(), None)

    assert result.is_valid is False
    assert result.error == UNTRUSTED_BOUNDARY_ERROR
    assert result.fitness < 0
    record = result.metadata["untrusted_boundary"]
    assert record["schema"] == UNTRUSTED_EVALUATOR_BOUNDARY_SCHEMA
    assert record["mode"] == "strict_untrusted"
    assert record["decision"] == "refused"
    assert record["reason"] == "isolated_runtime_unavailable"
    assert record["host_fallback"] == "never"
    assert record["host_subprocess_spawned"] is False
    assert "podman: not found on PATH" in record["message"]
    assert [stage.name for stage in result.stages] == ["syntax", "untrusted_boundary"]
    assert result.stages[-1].error == UNTRUSTED_BOUNDARY_ERROR
    result.to_dict()  # the refusal is a well-formed evaluate_io.v1 result


def test_non_rootless_runtime_is_unavailable_not_host_fallback(
    tmp_path: Path, forbid_host_spawn: None
) -> None:
    cli = FakeRuntimeCli(rootless_output="false")
    runner = OciCandidateRunner(_config(), which=lambda name: fake_exe(name), run_process=cli)
    evaluator = _strict_evaluator(tmp_path, runner)

    result = evaluator.evaluate(_workspace(), None)

    assert result.metadata["untrusted_boundary"]["reason"] == "isolated_runtime_unavailable"
    assert cli.run_calls == []


def test_available_runtime_still_refuses_host_validator_cascade(
    tmp_path: Path, forbid_host_spawn: None
) -> None:
    cli = FakeRuntimeCli()
    runner = OciCandidateRunner(_config(), which=lambda name: fake_exe(name), run_process=cli)
    evaluator = _strict_evaluator(tmp_path, runner)

    result = evaluator.evaluate(_workspace(), None)

    assert result.error == UNTRUSTED_BOUNDARY_ERROR
    assert result.metadata["untrusted_boundary"]["reason"] == "host_execution_refused"
    assert cli.run_calls == []


def test_missing_runtime_with_configured_stages_never_reaches_preflight(
    tmp_path: Path, forbid_host_spawn: None
) -> None:
    evaluator = _strict_evaluator(
        tmp_path,
        _missing_runtime_runner(),
        stages=[{"name": "embedded", "mode": "embedded_evaluate"}],
    )

    result = evaluator.evaluate(_workspace(), None)

    assert result.metadata["untrusted_boundary"]["reason"] == "isolated_runtime_unavailable"


def test_strict_internal_host_launch_points_refuse(tmp_path: Path, forbid_host_spawn: None) -> None:
    evaluator = _strict_evaluator(tmp_path, _missing_runtime_runner())

    with pytest.raises(UntrustedBoundaryError) as preflight:
        evaluator._preflight_contracts_once()
    with pytest.raises(UntrustedBoundaryError) as stage:
        evaluator._run_subprocess(_workspace(), stage_name="validate", timeout_sec=1.0)
    with pytest.raises(UntrustedBoundaryError) as embedded:
        evaluator._run_embedded_evaluate_subprocess(_workspace(), stage_name="e", timeout_sec=1.0)

    assert {preflight.value.reason, stage.value.reason, embedded.value.reason} == {
        "host_execution_refused"
    }


def test_strict_mode_without_runner_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        CascadeEvaluator(
            _problem(tmp_path / "problem"),
            validator_network_policy="deny",
            execution_boundary="strict_untrusted",
        )

    assert excinfo.value.reason == "isolated_runner_missing"


def test_run_isolated_missing_runtime_writes_and_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    boundary = UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=_missing_runtime_runner())

    def _no_materialize(*_args, **_kwargs):
        raise AssertionError("candidate files must not be written without a runtime")

    monkeypatch.setattr(CandidateWorkspace, "materialize", _no_materialize)

    with pytest.raises(UntrustedBoundaryError) as excinfo:
        boundary.run_isolated(_workspace(), ["python3", "main.py"], timeout_sec=5.0)

    assert excinfo.value.reason == "isolated_runtime_unavailable"


def test_run_isolated_uses_only_the_container_runtime() -> None:
    cli = FakeRuntimeCli()
    runner = OciCandidateRunner(_config(), runtime=PODMAN, run_process=cli)
    boundary = UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=runner)

    result = boundary.run_isolated(_workspace(), ["python3", "main.py"], timeout_sec=5.0)

    assert result.returncode == 0
    assert len(cli.run_calls) == 1
    argv = cli.run_calls[0]
    assert argv[0] == PODMAN.executable
    assert "--network=none" in argv
    assert result.boundary["untrusted_boundary"]["decision"] == "isolated"
    assert result.boundary["untrusted_boundary"]["host_fallback"] == "never"


def test_strict_preflight_checks_private_seccomp_copy(tmp_path, monkeypatch):
    source = tmp_path / "profile.json"
    source.write_bytes(b"{}")
    config = _config(
        seccomp_profile=str(source),
        seccomp_profile_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    cli = FakeRuntimeCli()
    runner = OciCandidateRunner(config, runtime=PODMAN, run_process=cli)
    boundary = UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=runner)
    copies = []

    def check(argv, config, *, seccomp_profile_path=None):
        assert seccomp_profile_path
        copy = Path(seccomp_profile_path)
        assert copy != source and copy.read_bytes() == source.read_bytes()
        copies.append(copy)
        option = f"--security-opt=seccomp={copy}"
        assert option in argv[:argv.index(IMAGE)]
        stripped = tuple(arg for arg in argv if arg != option)
        with pytest.raises(UntrustedBoundaryError) as error:
            check_untrusted_oci_launch(stripped, config, seccomp_profile_path=seccomp_profile_path)
        assert error.value.reason == "isolation_option_missing"
        return check_untrusted_oci_launch(argv, config, seccomp_profile_path=seccomp_profile_path)

    monkeypatch.setattr(evaluator_module, "check_untrusted_oci_launch", check)
    result = boundary.run_isolated(_workspace(), ["true"], timeout_sec=1)
    assert len(copies) == 1 and not copies[0].exists()
    assert result.returncode == 0 and len(cli.run_calls) == 1


def test_host_boundary_cannot_run_isolated() -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        UntrustedEvaluatorBoundary().run_isolated(_workspace(), ["true"], timeout_sec=1.0)

    assert excinfo.value.reason == "isolated_runner_missing"


# ---------------------------------------------------------------------------
# Network access is rejected
# ---------------------------------------------------------------------------


def test_strict_mode_rejects_host_inherited_network(tmp_path: Path) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        CascadeEvaluator(
            _problem(tmp_path / "problem"),
            validator_network_policy="host",
            execution_boundary=UntrustedEvaluatorBoundary(
                mode="strict_untrusted", runner=_missing_runtime_runner()
            ),
        )

    assert excinfo.value.reason == "host_network_requested"


def _launch_argv(tmp_path: Path, config: OciSandboxConfig | None = None) -> list[str]:
    config = config or _config()
    return list(
        build_oci_run_command(
            config,
            PODMAN,
            workspace_dir=tmp_path,
            command=["python3", "main.py"],
            container_name="libreevolve-test",
        )
    )


def _with_option(argv: list[str], option: str) -> list[str]:
    index = argv.index("--rm") + 1
    return [*argv[:index], option, *argv[index:]]


def test_compliant_launch_passes(tmp_path: Path) -> None:
    argv = _launch_argv(tmp_path)

    assert check_untrusted_oci_launch(argv, _config()) == tuple(argv)


@pytest.mark.parametrize(
    "option",
    [
        "--network=host",
        "--network=bridge",
        "--net=slirp4netns",
        "--network",
        "--add-host=metadata:169.254.169.254",
        "--dns=8.8.8.8",
        "--publish=8080:80",
        "-p=8080:80",
        "--publish-all",
    ],
)
def test_network_options_are_rejected(tmp_path: Path, option: str) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch(_with_option(_launch_argv(tmp_path), option), _config())

    assert excinfo.value.reason == "network_access_requested"


def test_missing_network_none_is_rejected(tmp_path: Path) -> None:
    argv = [arg for arg in _launch_argv(tmp_path) if arg != "--network=none"]

    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch(argv, _config())

    assert excinfo.value.reason == "network_access_requested"


# ---------------------------------------------------------------------------
# Unauthorized mounts are rejected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "option",
    [
        "--volume=/:/host",
        "-v=/etc:/etc:ro",
        "--volumes-from=other",
        "--device=/dev/kvm",
        "--mount=type=bind,src=/,dst=/host,readonly",
        "--mount=type=bind,src=/home,dst=/workspace/home,readonly",
        "--mount=type=volume,src=data,dst=/data",
        "--mount=type=bind,src=/srv,dst=/workspace,readonly,bind-propagation=rshared",
        "--tmpfs=/var/tmp:rw,size=1g",
    ],
)
def test_unauthorized_mounts_are_rejected(tmp_path: Path, option: str) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch(_with_option(_launch_argv(tmp_path), option), _config())

    assert excinfo.value.reason == "unauthorized_mount"


def test_writable_workspace_bind_is_rejected(tmp_path: Path) -> None:
    argv = [
        arg[: -len(",readonly")] if arg.startswith("--mount=") else arg
        for arg in _launch_argv(tmp_path)
    ]

    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch(argv, _config())

    assert excinfo.value.reason == "writable_workspace_mount"


def test_writable_workspace_config_is_rejected() -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        UntrustedEvaluatorBoundary(
            mode="strict_untrusted",
            runner=_missing_runtime_runner(workspace_writable=True),
        )

    assert excinfo.value.reason == "writable_workspace_mount"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"strict_image_digest": False}, "unpinned_image"),
        ({"require_rootless": False}, "rootless_not_required"),
    ],
)
def test_weakened_runner_config_is_rejected(overrides: dict, reason: str) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=_missing_runtime_runner(**overrides))

    assert excinfo.value.reason == reason


@pytest.mark.parametrize(
    ("option", "reason"),
    [
        ("--privileged", "isolation_weakening_option"),
        ("--cap-add=SYS_ADMIN", "isolation_weakening_option"),
        ("--security-opt=seccomp=unconfined", "isolation_weakening_option"),
        ("--pid=host", "isolation_weakening_option"),
    ],
)
def test_other_weakening_options_are_rejected(tmp_path: Path, option: str, reason: str) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch(_with_option(_launch_argv(tmp_path), option), _config())

    assert excinfo.value.reason == reason


def test_missing_isolation_option_is_rejected(tmp_path: Path) -> None:
    argv = [arg for arg in _launch_argv(tmp_path) if arg != "--cap-drop=ALL"]

    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch(argv, _config())

    assert excinfo.value.reason == "isolation_option_missing"


def test_malformed_launch_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UntrustedBoundaryError) as excinfo:
        check_untrusted_oci_launch([PODMAN.executable, "exec", IMAGE], _config())

    assert excinfo.value.reason == "malformed_launch"


# ---------------------------------------------------------------------------
# Host mode and identity
# ---------------------------------------------------------------------------


def test_host_mode_is_the_default_and_still_evaluates(tmp_path: Path) -> None:
    evaluator = CascadeEvaluator(_problem(tmp_path / "problem"), timeout_sec=30.0)

    result = evaluator.evaluate(_workspace(), None)

    assert evaluator.execution_boundary.mode == "host"
    assert result.is_valid is True
    assert "untrusted_boundary" not in result.metadata


def test_strict_boundary_changes_evaluator_identity_only_when_strict(tmp_path: Path) -> None:
    problem = _problem(tmp_path / "problem")
    plain = CascadeEvaluator(problem, validator_network_policy="deny")
    explicit_host = CascadeEvaluator(problem, validator_network_policy="deny", execution_boundary="host")
    strict = CascadeEvaluator(
        problem,
        validator_network_policy="deny",
        execution_boundary=UntrustedEvaluatorBoundary(
            mode="strict_untrusted", runner=_missing_runtime_runner()
        ),
    )

    assert evaluator_contract_sha256(plain) == evaluator_contract_sha256(explicit_host)
    assert evaluator_contract_sha256(strict) != evaluator_contract_sha256(plain)


def test_boundary_input_validation() -> None:
    with pytest.raises(ValueError):
        UntrustedEvaluatorBoundary(mode="sandbox_if_available")
    with pytest.raises(TypeError):
        UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        UntrustedBoundaryError("fell_back_to_host", "not a typed reason")
    assert "host_execution_refused" in UNTRUSTED_BOUNDARY_REASONS
    UntrustedEvaluatorBoundary().refuse_host_execution("validator")  # host mode allows it
