"""Offline tests for the OCI candidate runner.

All runtime interaction goes through injected ``which``/``run_process``
fakes. The single real-container test is skipped unless a rootless runtime
is detected and a locally present, digest-pinned image is named in
``LIBREEVOLVE_OCI_TEST_IMAGE``; it never pulls an image.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import run_candidate_workspace_in_oci
from libreevolve.core.external_command_policy import (
    ExternalCommandPolicy,
    ExternalCommandPolicyError,
    enforce_oci_run_policy,
)
from libreevolve.core.sandbox_oci import (
    CONTAINER_WORKSPACE_PATH,
    OciCandidateRunner,
    OciImageReferenceError,
    OciRuntime,
    OciRuntimeUnavailableError,
    OciSandboxConfig,
    build_oci_run_command,
    detect_oci_runtime,
    required_isolation_options,
    validate_image_reference,
)

DIGEST = "sha256:" + "a" * 64
IMAGE = f"docker.io/library/python:3.12-slim@{DIGEST}"
def fake_exe(name: str) -> str:
    """A platform-native absolute path for a mocked runtime executable."""
    return os.path.abspath(os.path.join(os.sep, "usr", "bin", name))


PODMAN = OciRuntime(name="podman", executable=fake_exe("podman"), rootless=True, version="podman 5")


class FakeRuntimeCli:
    """Records calls and answers like a podman/docker CLI would."""

    def __init__(
        self,
        *,
        rootless_output: str = "true",
        run_result: subprocess.CompletedProcess | None = None,
        timeout_on_run: bool = False,
        info_returncode: int = 0,
    ) -> None:
        self.calls: list[dict] = []
        self.rootless_output = rootless_output
        self.run_result = run_result
        self.timeout_on_run = timeout_on_run
        self.info_returncode = info_returncode

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{Path(argv[0]).name} version 5.0\n", stderr="")
        if argv[1] == "info":
            return subprocess.CompletedProcess(argv, self.info_returncode, stdout=self.rootless_output + "\n", stderr="")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[1] == "run":
            if self.timeout_on_run:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=b"partial", stderr=None)
            return self.run_result or subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
        raise AssertionError(f"unexpected CLI call {argv}")


def which_only(*names: str):
    return lambda name: fake_exe(name) if name in names else None


# --- image references -----------------------------------------------------


@pytest.mark.parametrize(
    "image",
    [
        IMAGE,
        f"python@{DIGEST}",
        f"registry.example.test:5000/team/runner@{DIGEST}",
        f"ghcr.io/org/my-image:v1.2@{DIGEST}",
    ],
)
def test_digest_pinned_references_are_accepted(image):
    assert validate_image_reference(image) == image


@pytest.mark.parametrize("image", ["python:3.12", "python", "ghcr.io/org/image:latest"])
def test_strict_digest_rejects_mutable_tags(image):
    with pytest.raises(OciImageReferenceError, match="not pinned"):
        validate_image_reference(image)
    with pytest.raises(OciImageReferenceError):
        OciSandboxConfig(image=image)


def test_non_strict_mode_accepts_tag_but_reports_unpinned():
    config = OciSandboxConfig(image="python:3.12", strict_image_digest=False)
    assert config.image_digest_pinned is False


@pytest.mark.parametrize(
    "image",
    [
        "",
        "--privileged",
        "python@sha256:abc",
        "python@sha256:" + "A" * 64,
        "python@md5:" + "a" * 32,
        "Python@" + DIGEST,
        "python @" + DIGEST,
    ],
)
def test_malformed_references_are_rejected(image):
    with pytest.raises(OciImageReferenceError):
        validate_image_reference(image, strict_image_digest=False)


# --- config validation ----------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"memory_limit_mb": 0},
        {"memory_limit_mb": True},
        {"pids_limit": -1},
        {"cpu_quota": 0},
        {"cpu_quota": float("inf")},
        {"tmpfs_size_mb": 0},
        {"tmpfs_path": "/"},
        {"tmpfs_path": "/workspace"},
        {"tmpfs_path": "relative"},
        {"user": "0:0"},
        {"user": "root"},
        {"runtime": "lxc"},
        {"env": (("BAD-NAME", "x"),)},
        {"env": [("A", "b")]},
    ],
)
def test_invalid_config_is_rejected(kwargs):
    with pytest.raises(ValueError):
        OciSandboxConfig(image=IMAGE, **kwargs)


# --- command construction -------------------------------------------------


def test_build_command_exact_argv(tmp_path):
    config = OciSandboxConfig(
        image=IMAGE,
        memory_limit_mb=256,
        cpu_quota=0.5,
        pids_limit=32,
        tmpfs_size_mb=16,
        env=(("PYTHONHASHSEED", "0"),),
    )
    argv = build_oci_run_command(
        config,
        PODMAN,
        workspace_dir=tmp_path,
        command=["python3", "main.py"],
        container_name="libreevolve-test",
    )
    assert argv == (
        fake_exe("podman"),
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m",
        "--memory=256m",
        "--memory-swap=256m",
        "--cpus=0.5",
        "--pids-limit=32",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--pull=never",
        "--name=libreevolve-test",
        "--workdir=/workspace",
        f"--mount=type=bind,src={tmp_path.resolve()},dst=/workspace,readonly",
        "--env=PYTHONHASHSEED=0",
        IMAGE,
        "python3",
        "main.py",
    )


def test_compiled_language_profile_allows_exec_scratch_and_writable_workspace(tmp_path):
    config = OciSandboxConfig(image=IMAGE, tmpfs_noexec=False, workspace_writable=True, cpu_quota=2)
    argv = build_oci_run_command(
        config, PODMAN, workspace_dir=tmp_path, command=["sh", "-c", "cc x.c && ./a.out"],
        container_name="c1", interactive=True,
    )
    assert "--tmpfs=/tmp:rw,nosuid,nodev,size=64m" in argv
    assert "--cpus=2" in argv
    assert f"--mount=type=bind,src={tmp_path.resolve()},dst=/workspace" in argv
    assert "--interactive" in argv
    assert argv.index("--interactive") < argv.index(IMAGE)


def test_build_command_rejects_bad_inputs(tmp_path):
    config = OciSandboxConfig(image=IMAGE)
    with pytest.raises(ValueError):
        build_oci_run_command(config, PODMAN, workspace_dir=tmp_path, command="python3 main.py", container_name="c")
    with pytest.raises(ValueError):
        build_oci_run_command(config, PODMAN, workspace_dir=tmp_path, command=["x"], container_name="bad name")
    bad_dir = tmp_path / "a,b"
    bad_dir.mkdir()
    with pytest.raises(Exception, match="must not contain ','"):
        build_oci_run_command(config, PODMAN, workspace_dir=bad_dir, command=["x"], container_name="c")


# --- argv policy ----------------------------------------------------------


def _policy_check(argv, config):
    return enforce_oci_run_policy(
        argv,
        image=config.image,
        required_options=required_isolation_options(config),
        allowed_mounts={CONTAINER_WORKSPACE_PATH: not config.workspace_writable},
    )


def test_policy_accepts_built_command(tmp_path):
    config = OciSandboxConfig(image=IMAGE)
    argv = build_oci_run_command(config, PODMAN, workspace_dir=tmp_path, command=["true"], container_name="c")
    assert _policy_check(argv, config) == argv
    assert ExternalCommandPolicy(frozenset({"podman", "docker"})).validate(argv) == argv


@pytest.mark.parametrize(
    "extra",
    [
        "--privileged",
        "--network=host",
        "--net=bridge",
        "--network",
        "--cap-add=SYS_ADMIN",
        "--security-opt=seccomp=unconfined",
        "--pid=host",
        "--userns=host",
        "--device=/dev/kvm",
        "-v",
        "--volume=/:/host",
        "--mount=type=bind,src=/,dst=/host",
        "--mount=type=volume,src=data,dst=/workspace",
    ],
)
def test_policy_rejects_isolation_weakening_options(tmp_path, extra):
    config = OciSandboxConfig(image=IMAGE)
    argv = list(build_oci_run_command(config, PODMAN, workspace_dir=tmp_path, command=["true"], container_name="c"))
    argv.insert(argv.index(IMAGE), extra)
    with pytest.raises(ExternalCommandPolicyError):
        _policy_check(argv, config)


@pytest.mark.parametrize("dropped", ["--network=none", "--read-only", "--pids-limit=64", "--memory=512m", "--cap-drop=ALL"])
def test_policy_requires_every_isolation_option(tmp_path, dropped):
    config = OciSandboxConfig(image=IMAGE)
    argv = list(build_oci_run_command(config, PODMAN, workspace_dir=tmp_path, command=["true"], container_name="c"))
    argv.remove(dropped)
    with pytest.raises(ExternalCommandPolicyError, match="missing required"):
        _policy_check(argv, config)


def test_policy_requires_readonly_workspace_mount(tmp_path):
    config = OciSandboxConfig(image=IMAGE)
    argv = [a.replace(",readonly", "") for a in build_oci_run_command(
        config, PODMAN, workspace_dir=tmp_path, command=["true"], container_name="c")]
    with pytest.raises(ExternalCommandPolicyError, match="read-only"):
        _policy_check(argv, config)


def test_policy_only_inspects_options_before_image(tmp_path):
    # Candidate arguments after the image are the container's own argv.
    config = OciSandboxConfig(image=IMAGE)
    argv = build_oci_run_command(
        config, PODMAN, workspace_dir=tmp_path, command=["echo", "--privileged"], container_name="c")
    assert _policy_check(argv, config) == argv


@pytest.mark.parametrize(
    "argv",
    [
        [],
        "podman run",
        ["podman", "run"],
        ["/usr/bin/bash", "-c", "x"],
        ["/usr/bin/podman", "run\x00"],
        ["/usr/bin/podman", 3],
    ],
)
def test_external_command_policy_rejects(argv):
    with pytest.raises(ExternalCommandPolicyError):
        ExternalCommandPolicy(frozenset({"podman", "docker"})).validate(argv)


def test_external_command_policy_accepts_windows_exe_suffix():
    argv = ["C:\\Program Files\\Docker\\docker.exe", "run"] if os.name == "nt" else ["/opt/docker.exe", "run"]
    assert ExternalCommandPolicy(frozenset({"docker"})).validate(argv)[1] == "run"


# --- runtime detection (mocked CLI) ---------------------------------------


def test_detect_fails_closed_when_no_runtime_present():
    fake = FakeRuntimeCli()
    with pytest.raises(OciRuntimeUnavailableError, match="podman: not found.*docker: not found"):
        detect_oci_runtime(which=which_only(), run_process=fake)
    assert fake.calls == []


def test_detect_prefers_podman_and_probes_rootless():
    fake = FakeRuntimeCli(rootless_output="true")
    runtime = detect_oci_runtime(which=which_only("podman", "docker"), run_process=fake)
    assert runtime == OciRuntime("podman", fake_exe("podman"), True, "podman version 5.0")
    assert [c["argv"] for c in fake.calls] == [
        [fake_exe("podman"), "--version"],
        [fake_exe("podman"), "info", "--format", "{{.Host.Security.Rootless}}"],
    ]


def test_detect_falls_back_to_rootless_docker():
    fake = FakeRuntimeCli(rootless_output='["name=seccomp,profile=builtin","name=rootless"]')
    runtime = detect_oci_runtime(which=which_only("docker"), run_process=fake)
    assert runtime.name == "docker" and runtime.rootless is True
    assert fake.calls[-1]["argv"] == [fake_exe("docker"), "info", "--format", "{{json .SecurityOptions}}"]


def test_detect_keeps_absolute_which_result_and_anchors_relative_one():
    fake = FakeRuntimeCli(rootless_output="true")
    absolute = fake_exe("podman")
    runtime = detect_oci_runtime("podman", which=lambda name: absolute, run_process=fake)
    assert runtime.executable == absolute
    relative = os.path.join("bin", "podman")
    runtime = detect_oci_runtime("podman", which=lambda name: relative, run_process=fake)
    assert os.path.isabs(runtime.executable)
    assert runtime.executable == os.path.abspath(relative)
    assert fake.calls[-1]["argv"][0] == os.path.abspath(relative)


def test_detect_rejects_rootful_runtime_unless_allowed():
    fake = FakeRuntimeCli(rootless_output='["name=seccomp,profile=builtin"]')
    with pytest.raises(OciRuntimeUnavailableError, match="not rootless"):
        detect_oci_runtime("docker", which=which_only("docker"), run_process=fake)
    runtime = detect_oci_runtime(
        "docker", require_rootless=False, which=which_only("docker"), run_process=fake)
    assert runtime.rootless is False


def test_detect_treats_failing_probe_as_unavailable():
    fake = FakeRuntimeCli(info_returncode=125)
    with pytest.raises(OciRuntimeUnavailableError, match="probe failed"):
        detect_oci_runtime("podman", which=which_only("podman"), run_process=fake)


def test_detect_treats_oserror_as_unavailable():
    def broken(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    with pytest.raises(OciRuntimeUnavailableError):
        detect_oci_runtime(which=which_only("podman"), run_process=broken)


# --- runner ---------------------------------------------------------------


def test_runner_fails_closed_without_runtime(tmp_path):
    fake = FakeRuntimeCli()
    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), which=which_only(), run_process=fake)
    with pytest.raises(OciRuntimeUnavailableError):
        runner.run(tmp_path, ["python3", "main.py"], timeout_sec=5)
    assert fake.calls == []


def test_runner_rejects_rootful_injected_runtime():
    rootful = OciRuntime("docker", fake_exe("docker"), rootless=False)
    with pytest.raises(OciRuntimeUnavailableError):
        OciCandidateRunner(OciSandboxConfig(image=IMAGE), runtime=rootful)


def test_runner_launches_validated_argv(tmp_path):
    fake = FakeRuntimeCli(run_result=subprocess.CompletedProcess([], 3, stdout="out", stderr="err"))
    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), which=which_only("podman"), run_process=fake)
    result = runner.run(tmp_path, ["python3", "main.py"], timeout_sec=7, stdin_text="data")
    run_call = fake.calls[-1]
    assert run_call["argv"] == list(result.argv)
    assert run_call["timeout"] == 7.0
    assert run_call["input"] == "data"
    assert "--interactive" in result.argv
    assert f"--name={result.container_name}" in result.argv
    assert (result.returncode, result.stdout, result.stderr, result.timed_out) == (3, "out", "err", False)
    boundary = result.boundary
    assert boundary["network"] == "none"
    assert boundary["root_filesystem"] == "read_only"
    assert boundary["image_digest_pinned"] is True
    assert boundary["resource_limits"] == {
        "memory_mb": 512, "swap": "none_beyond_memory_limit", "cpus": 1.0, "pids": 64}
    assert boundary["security_sandbox"] == "oci_isolation_requested_not_audited"


def test_runner_without_stdin_uses_devnull(tmp_path):
    fake = FakeRuntimeCli()
    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), runtime=PODMAN, run_process=fake)
    result = runner.run(tmp_path, ["true"], timeout_sec=1)
    assert fake.calls[0]["stdin"] is subprocess.DEVNULL
    assert fake.calls[0]["input"] is None
    assert "--interactive" not in result.argv


def test_runner_timeout_force_removes_container(tmp_path):
    fake = FakeRuntimeCli(timeout_on_run=True)
    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), runtime=PODMAN, run_process=fake)
    result = runner.run(tmp_path, ["sleep", "100"], timeout_sec=0.5)
    assert result.timed_out is True
    assert result.returncode is None
    assert result.stdout == "partial"
    assert fake.calls[-1]["argv"] == [fake_exe("podman"), "rm", "--force", result.container_name]
    assert result.cleanup["ok"] is True


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), True])
def test_runner_rejects_bad_timeout(tmp_path, timeout):
    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), runtime=PODMAN, run_process=FakeRuntimeCli())
    with pytest.raises(ValueError):
        runner.run(tmp_path, ["true"], timeout_sec=timeout)


# --- evaluator integration ------------------------------------------------


def test_evaluator_helper_materializes_and_mounts_workspace():
    seen = {}

    def fake_run(argv, **kwargs):
        if argv[1] != "run":
            return FakeRuntimeCli()(argv, **kwargs)
        mount = next(a for a in argv if a.startswith("--mount="))
        src = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        seen["main"] = (src / "main.py").read_text(encoding="utf-8")
        seen["dir_mode"] = stat.S_IMODE(src.stat().st_mode)
        seen["file_mode"] = stat.S_IMODE((src / "main.py").stat().st_mode)
        seen["src"] = src
        return subprocess.CompletedProcess(argv, 0, stdout="token=sk-" + "x" * 40 + "\n" + "y" * 50, stderr="")

    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), runtime=PODMAN, run_process=fake_run)
    workspace = CandidateWorkspace.from_code("print('hi')\n")
    result = run_candidate_workspace_in_oci(
        workspace, ["python3", "main.py"], runner, timeout_sec=5, output_max_chars=30)
    assert seen["main"] == "print('hi')\n"
    if os.name != "nt":
        assert seen["dir_mode"] == 0o755
        assert seen["file_mode"] == 0o644
    assert not seen["src"].exists()
    assert len(result.stdout) <= 30
    assert "x" * 40 not in result.stdout
    assert result.boundary["diagnostic_output"]["stdout"]["truncated"] is True
    assert result.boundary["primary_file"] == "main.py"


def test_evaluator_helper_fails_closed_before_materializing(monkeypatch):
    calls = []
    monkeypatch.setattr(CandidateWorkspace, "materialize", lambda self, root: calls.append(root))
    runner = OciCandidateRunner(OciSandboxConfig(image=IMAGE), which=which_only(), run_process=FakeRuntimeCli())
    with pytest.raises(OciRuntimeUnavailableError):
        run_candidate_workspace_in_oci(
            CandidateWorkspace.from_code("x = 1\n"), ["python3", "main.py"], runner, timeout_sec=5)
    assert calls == []


# --- real container (skipped unless available) ----------------------------


def _real_runtime_or_skip() -> tuple[OciRuntime, str]:
    image = os.environ.get("LIBREEVOLVE_OCI_TEST_IMAGE")
    if not image:
        pytest.skip("set LIBREEVOLVE_OCI_TEST_IMAGE to a local digest-pinned python image")
    if not (shutil.which("podman") or shutil.which("docker")):
        pytest.skip("no podman or docker runtime on PATH")
    try:
        return detect_oci_runtime(), image
    except OciRuntimeUnavailableError as exc:
        pytest.skip(str(exc))


def test_real_container_has_no_network_and_read_only_root():
    runtime, image = _real_runtime_or_skip()
    runner = OciCandidateRunner(OciSandboxConfig(image=image), runtime=runtime)
    code = (
        "import socket, pathlib\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 53), timeout=2); print('net=yes')\n"
        "except OSError:\n"
        "    print('net=no')\n"
        "try:\n"
        "    pathlib.Path('/rootfs-probe').write_text('x'); print('root=rw')\n"
        "except OSError:\n"
        "    print('root=ro')\n"
        "pathlib.Path('/tmp/s').write_text('x'); print('tmp=rw')\n"
    )
    result = run_candidate_workspace_in_oci(
        CandidateWorkspace.from_code(code), ["python3", "main.py"], runner, timeout_sec=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["net=no", "root=ro", "tmp=rw"]
