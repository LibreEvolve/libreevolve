"""Offline checks for OCI resource-limit launch policy."""

import os
import signal
import subprocess
import hashlib

import pytest

import libreevolve.core.sandbox_oci as sandbox
from libreevolve.core.oci_command_policy import OciCommandPolicyError

IMAGE = "python@sha256:" + "a" * 64


def fake_exe(name):
    """Return a platform-native absolute path for a mocked runtime."""
    return os.path.abspath(os.path.join(os.sep, "usr", "bin", name))


@pytest.mark.parametrize("field,value", [
    ("ulimit_core", -1), ("ulimit_core", True), ("ulimit_core", 1.5),
    ("ulimit_core", None), ("ulimit_nofile", 0), ("ulimit_nofile", -1),
    ("ulimit_nofile", False), ("ulimit_nofile", 2.5),
])
def test_invalid_limits(field, value):
    with pytest.raises(ValueError):
        sandbox.OciSandboxConfig(image=IMAGE, **{field: value})


@pytest.mark.parametrize("runtime_name", ["podman", "docker"])
@pytest.mark.parametrize("limits,expected", [
    ({}, ["--ulimit=core=0:0"]),
    ({"ulimit_core": 12, "ulimit_nofile": 128},
     ["--ulimit=core=12:12", "--ulimit=nofile=128:128"]),
])
def test_fake_launch_passes_limits(tmp_path, runtime_name, limits, expected):
    calls = []
    def fake(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    config = sandbox.OciSandboxConfig(image=IMAGE, **limits)
    runtime = sandbox.OciRuntime(runtime_name, fake_exe(runtime_name), True)
    result = sandbox.OciCandidateRunner(config, runtime, run_process=fake).run(
        tmp_path, ["echo", "--ulimit=core=999:999"], timeout_sec=1)
    before = result.argv[:result.argv.index(IMAGE)]
    assert [arg for arg in before if arg.startswith("--ulimit")] == expected
    assert list(result.argv[result.argv.index(IMAGE) + 1:]) == ["echo", "--ulimit=core=999:999"]
    assert calls == [list(result.argv)]


@pytest.mark.parametrize("runtime_name", ["podman", "docker"])
@pytest.mark.parametrize("mutation", ["missing_core", "missing_nofile", "duplicate_core", "duplicate_nofile", "conflict_core", "conflict_nofile", "unrequested", "split"])
def test_invalid_limits_refused_before_launch(tmp_path, monkeypatch, runtime_name, mutation):
    config = sandbox.OciSandboxConfig(image=IMAGE, ulimit_nofile=128)
    runtime = sandbox.OciRuntime(runtime_name, fake_exe(runtime_name), True)
    original = sandbox.build_oci_run_command
    def altered(*args, **kwargs):
        argv = list(original(*args, **kwargs))
        if mutation.startswith("missing_"):
            kind = mutation.removeprefix("missing_")
            argv.remove(next(a for a in argv if a.startswith(f"--ulimit={kind}=")))
        else:
            extra = {
                "duplicate_core": "--ulimit=core=0:0",
                "duplicate_nofile": "--ulimit=nofile=128:128",
                "conflict_core": "--ulimit=core=1:1",
                "conflict_nofile": "--ulimit=nofile=256:256",
                "unrequested": "--ulimit=nproc=100:100",
                "split": "--ulimit",
            }[mutation]
            argv.insert(argv.index(IMAGE), extra)
        return tuple(argv)
    monkeypatch.setattr(sandbox, "build_oci_run_command", altered)
    calls = []
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
    expected = {
        "missing_core": "missing required isolation options:.*--ulimit=core=0:0",
        "missing_nofile": "missing required isolation options:.*--ulimit=nofile=128:128",
        "duplicate_core": "unexpected or repeated OCI limit '--ulimit=core=0:0'",
        "duplicate_nofile": "unexpected or repeated OCI limit '--ulimit=nofile=128:128'",
        "conflict_core": "unexpected or repeated OCI limit '--ulimit=core=1:1'",
        "conflict_nofile": "unexpected or repeated OCI limit '--ulimit=nofile=256:256'",
        "unrequested": "unexpected or repeated OCI limit '--ulimit=nproc=100:100'",
        "split": "unexpected or repeated OCI limit '--ulimit'",
    }[mutation]
    with pytest.raises(OciCommandPolicyError, match=expected):
        runner.run(tmp_path, ["true"], timeout_sec=1)
    assert calls == []


def test_unconfigured_nofile_is_refused(tmp_path, monkeypatch):
    config = sandbox.OciSandboxConfig(image=IMAGE)
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    original = sandbox.build_oci_run_command

    def altered(*args, **kwargs):
        argv = list(original(*args, **kwargs))
        argv.insert(argv.index(IMAGE), "--ulimit=nofile=128:128")
        return tuple(argv)

    monkeypatch.setattr(sandbox, "build_oci_run_command", altered)
    calls = []
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
    with pytest.raises(OciCommandPolicyError, match="unexpected or repeated OCI limit '--ulimit=nofile=128:128'"):
        runner.run(tmp_path, ["true"], timeout_sec=1)
    assert calls == []


def test_seccomp_profile_is_pinned_and_private_copy_cleaned(tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO"}', encoding="utf-8")
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "run":
            option = next(a for a in argv if a.startswith("--security-opt=seccomp="))
            private = option.split("=", 2)[2]
            assert open(private, "rb").read() == profile.read_bytes()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    config = sandbox.OciSandboxConfig(
        image=IMAGE, seccomp_profile=str(profile), seccomp_profile_sha256=digest
    )
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    result = sandbox.OciCandidateRunner(config, runtime, run_process=fake).run(
        tmp_path, ["true"], timeout_sec=1
    )
    assert any(a.startswith("--security-opt=seccomp=") for a in result.argv)
    private_path = next(a.split("=", 2)[2] for a in result.argv if a.startswith("--security-opt=seccomp="))
    assert not os.path.exists(private_path)
    assert str(profile) not in repr(result.boundary)
    assert result.boundary["seccomp_profile"] == {"enabled": True, "sha256": digest}


@pytest.mark.parametrize("kwargs", [
    {"seccomp_profile": "/tmp/profile.json"},
    {"seccomp_profile_sha256": "a" * 64},
    {"seccomp_profile": "x", "seccomp_profile_sha256": "bad"},
])
def test_seccomp_requires_profile_and_sha256(kwargs):
    with pytest.raises(ValueError):
        sandbox.OciSandboxConfig(image=IMAGE, **kwargs)


def test_seccomp_rejects_malformed_and_mismatched_profile(tmp_path):
    profile = tmp_path / "profile.json"
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    for content, digest in [(b"[]", hashlib.sha256(b"[]").hexdigest()),
                            (b"{", hashlib.sha256(b"{").hexdigest()),
                            (b"{}", "0" * 64)]:
        profile.write_bytes(content)
        config = sandbox.OciSandboxConfig(image=IMAGE, seccomp_profile=str(profile), seccomp_profile_sha256=digest)
        calls = []
        runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
        with pytest.raises(sandbox.OciSandboxError):
            runner.run(tmp_path, ["true"], timeout_sec=1)
        assert calls == []


def test_seccomp_cleanup_on_launch_error_and_timeout(tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text("{}", encoding="utf-8")
    config = sandbox.OciSandboxConfig(image=IMAGE, seccomp_profile=str(profile), seccomp_profile_sha256=hashlib.sha256(b"{}").hexdigest())
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    seen = []
    def fail(argv, **kwargs):
        if argv[1] == "run":
            seen.append(next(a.split("=", 2)[2] for a in argv if a.startswith("--security-opt=seccomp=")))
            raise OSError("launch failed")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    with pytest.raises(OSError):
        sandbox.OciCandidateRunner(config, runtime, run_process=fail).run(tmp_path, ["true"], timeout_sec=1)
    assert seen and not os.path.exists(seen[0])


def test_seccomp_cleanup_on_timeout_and_unchanged_defaults(tmp_path):
    config = sandbox.OciSandboxConfig(image=IMAGE)
    assert config.seccomp_profile is None
    assert config.seccomp_profile_sha256 is None
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    assert not any("seccomp=" in option for option in sandbox.required_isolation_options(config))

    profile = tmp_path / "profile.json"
    profile.write_text("{}", encoding="utf-8")
    config = sandbox.OciSandboxConfig(
        image=IMAGE,
        seccomp_profile=str(profile),
        seccomp_profile_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    seen = []

    def timeout(argv, **kwargs):
        if argv[1] == "run":
            seen.append(next(a.split("=", 2)[2] for a in argv if a.startswith("--security-opt=seccomp=")))
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    result = sandbox.OciCandidateRunner(config, runtime, run_process=timeout).run(
        tmp_path, ["true"], timeout_sec=1
    )
    assert result.timed_out
    assert seen and not os.path.exists(seen[0])


@pytest.mark.parametrize("mutation", ["extra", "wrong", "duplicate"])
def test_seccomp_policy_rejects_unconfigured_or_conflicting_settings(tmp_path, monkeypatch, mutation):
    config = sandbox.OciSandboxConfig(image=IMAGE)
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    original = sandbox.build_oci_run_command

    def altered(*args, **kwargs):
        argv = list(original(*args, **kwargs))
        option = {
            "extra": "--security-opt=seccomp=/tmp/other.json",
            "wrong": "--security-opt=seccomp=unconfined",
            "duplicate": "--security-opt=no-new-privileges",
        }[mutation]
        argv.insert(argv.index(IMAGE), option)
        return tuple(argv)

    monkeypatch.setattr(sandbox, "build_oci_run_command", altered)
    calls = []
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
    with pytest.raises(OciCommandPolicyError):
        runner.run(tmp_path, ["true"], timeout_sec=1)
    assert calls == []


@pytest.mark.parametrize("mutation", ["missing", "wrong_path", "duplicate", "missing_nnp"])
def test_seccomp_policy_requires_exact_profile_and_no_new_privileges(tmp_path, monkeypatch, mutation):
    profile = tmp_path / "profile.json"
    profile.write_text("{}", encoding="utf-8")
    config = sandbox.OciSandboxConfig(
        image=IMAGE,
        seccomp_profile=str(profile),
        seccomp_profile_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    original = sandbox.build_oci_run_command

    def altered(*args, **kwargs):
        argv = list(original(*args, **kwargs))
        index = next(i for i, arg in enumerate(argv) if arg.startswith("--security-opt=seccomp="))
        if mutation == "missing":
            argv.pop(index)
        elif mutation == "wrong_path":
            argv[index] = "--security-opt=seccomp=/tmp/unselected.json"
        elif mutation == "duplicate":
            argv.insert(index, argv[index])
        else:
            argv.remove("--security-opt=no-new-privileges")
        return tuple(argv)

    monkeypatch.setattr(sandbox, "build_oci_run_command", altered)
    calls = []
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
    with pytest.raises(OciCommandPolicyError):
        runner.run(tmp_path, ["true"], timeout_sec=1)
    assert calls == []


def test_seccomp_requires_bounded_regular_file(tmp_path):
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b" " * (1024 * 1024 + 1))
    config = sandbox.OciSandboxConfig(
        image=IMAGE,
        seccomp_profile=str(oversized),
        seccomp_profile_sha256=hashlib.sha256(oversized.read_bytes()).hexdigest(),
    )
    calls = []
    with pytest.raises(sandbox.OciSandboxError, match="bounded regular file|1 MiB"):
        sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a)).run(
            tmp_path, ["true"], timeout_sec=1
        )
    assert calls == []


@pytest.mark.skipif(not getattr(os, "O_NOFOLLOW", 0), reason="requires O_NOFOLLOW")
def test_seccomp_rejects_symlink(tmp_path):
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    calls = []
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlink: {exc}")
    linked_config = sandbox.OciSandboxConfig(
        image=IMAGE,
        seccomp_profile=str(link),
        seccomp_profile_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    with pytest.raises(OSError):
        sandbox.OciCandidateRunner(linked_config, runtime, run_process=lambda *a, **kw: calls.append(a)).run(
            tmp_path, ["true"], timeout_sec=1
        )
    assert calls == []


@pytest.mark.skipif(
    not (hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK") and hasattr(signal, "alarm")),
    reason="requires nonblocking FIFOs and SIGALRM",
)
def test_seccomp_rejects_fifo_without_waiting_for_writer(tmp_path):
    fifo = tmp_path / "profile.fifo"
    os.mkfifo(fifo)
    config = sandbox.OciSandboxConfig(
        image=IMAGE, seccomp_profile=str(fifo), seccomp_profile_sha256="0" * 64,
    )
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=pytest.fail)

    def timed_out(*_):
        pytest.fail("opening the profile blocked waiting for a writer")

    previous = signal.signal(signal.SIGALRM, timed_out)
    try:
        signal.alarm(2)
        with pytest.raises(sandbox.OciSandboxError, match="bounded regular file"):
            runner.run(tmp_path, ["true"], timeout_sec=1)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_seccomp_rejects_non_json_constants(tmp_path, constant, mocker):
    profile = tmp_path / "profile.json"
    profile.write_bytes(f'{{"values":[{constant}]}}'.encode())
    config = sandbox.OciSandboxConfig(
        image=IMAGE, seccomp_profile=str(profile),
        seccomp_profile_sha256=hashlib.sha256(profile.read_bytes()).hexdigest(),
    )
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    launch = mocker.Mock()
    with pytest.raises(sandbox.OciSandboxError, match="valid JSON"):
        sandbox.OciCandidateRunner(config, runtime, run_process=launch).run(
            tmp_path, ["true"], timeout_sec=1
        )
    launch.assert_not_called()


@pytest.mark.parametrize("configured,path", [
    (True, None), (True, ""), (True, "unconfined"), (False, "copy.json"), (False, ""),
])
@pytest.mark.parametrize("builder", [False, True])
def test_seccomp_helpers_require_consistent_preparation(tmp_path, configured, path, builder):
    config = sandbox.OciSandboxConfig(
        image=IMAGE,
        seccomp_profile="source.json" if configured else None,
        seccomp_profile_sha256="a" * 64 if configured else None,
    )
    with pytest.raises(sandbox.OciSandboxError, match="seccomp"):
        if builder:
            sandbox.build_oci_run_command(
                config, sandbox.OciRuntime("podman", fake_exe("podman"), True),
                workspace_dir=tmp_path, command=["true"], container_name="test",
                seccomp_profile_path=path,
            )
        else:
            sandbox.required_isolation_options(config, seccomp_profile_path=path)
