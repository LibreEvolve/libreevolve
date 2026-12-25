"""Real-subprocess tests for restricted candidate workers (#330).

Every test launches real child processes and stays offline: the only sockets
are a loopback listener owned by the test. A layer the host cannot provide is
skipped with an explicit reason taken from the probe, never asserted.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import textwrap

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.candidate_runner import (
    HOST_RESTRICTED_EXECUTION_ENVIRONMENT,
    CandidateRunnerConfigError,
    CandidateRunnerExecutor,
    normalize_build_systems,
    normalize_execution_environment,
    normalize_language_runners,
)
from libreevolve.core.restricted_worker import (
    ISOLATION_LAYERS,
    LAYER_ACTIVE,
    LAYER_STATUSES,
    RESTRICTED_WORKER_FAILURE_REASONS,
    RESTRICTED_WORKER_ISOLATION_SCHEMA,
    RESTRICTED_WORKER_RESULT_SCHEMA,
    RestrictedWorkerConfigError,
    RestrictedWorkerLimits,
    RestrictedWorkerPolicy,
    launch_restricted,
    launch_restricted_python,
    layer_status,
    probe_isolation_capabilities,
    scrub_environment,
)

POSIX = os.name != "nt"
FAKE_SECRET = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2m3"  # pragma: allowlist secret


def _probe_layer(layer: str) -> str:
    return layer_status(probe_isolation_capabilities(), layer)


def _require_layer(*layers: str) -> None:
    statuses = {layer: _probe_layer(layer) for layer in layers}
    if not any(status == LAYER_ACTIVE for status in statuses.values()):
        detail = {
            layer: (probe_isolation_capabilities()["layers"][layer].get("detail") or status)
            for layer, status in statuses.items()
        }
        pytest.skip(f"isolation layer unavailable on {sys.platform}: {detail}")


def _policy(**limits: object) -> RestrictedWorkerPolicy:
    limits.setdefault("wall_timeout_sec", 60.0)
    return RestrictedWorkerPolicy(limits=RestrictedWorkerLimits(**limits))  # type: ignore[arg-type]


def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


@pytest.fixture
def listener():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    server.settimeout(0.2)
    try:
        yield server
    finally:
        server.close()


def _accepted_nothing(server: socket.socket) -> bool:
    try:
        conn, _ = server.accept()
    except (socket.timeout, TimeoutError, OSError):
        return True
    conn.close()
    return False


# ---------------------------------------------------------------------------
# Isolation record
# ---------------------------------------------------------------------------


def test_isolation_record_names_every_layer_and_never_claims_a_sandbox() -> None:
    result = launch_restricted([sys.executable, "-c", "print('ok')"], policy=_policy())
    assert result.ok, result.to_dict()
    assert result.stdout.strip() == "ok"
    record = result.isolation
    assert record["schema"] == RESTRICTED_WORKER_ISOLATION_SCHEMA
    assert record["security_sandbox"] is False
    assert "not a security sandbox" in record["boundary_note"]
    assert list(record["layers"]) == list(ISOLATION_LAYERS)
    for name, entry in record["layers"].items():
        assert entry["status"] in LAYER_STATUSES, (name, entry)
        assert entry["status"] != "unknown", (name, entry)
    assert record["layers"]["seccomp_filter"]["status"] == "unavailable"
    assert record["layers"]["environment_scrub"]["status"] == LAYER_ACTIVE
    assert record["layers"]["private_tmpdir"]["status"] == LAYER_ACTIVE
    assert record["kernel_network_isolation"] == (
        record["layers"]["network_namespace"]["status"] == LAYER_ACTIVE
    )
    if POSIX:
        assert record["layers"]["windows_job_object"]["status"] == "not_applicable"
        assert record["layers"]["rlimit_cpu"]["status"] == LAYER_ACTIVE
    else:
        assert record["layers"]["rlimit_cpu"]["status"] == "not_applicable"
    payload = result.to_dict()
    assert payload["schema"] == RESTRICTED_WORKER_RESULT_SCHEMA
    json.dumps(payload)


def test_network_allowed_policy_reports_network_layers_not_configured(tmp_path: Path) -> None:
    script = _script(tmp_path, "noop.py", "print('ran')\n")
    result = launch_restricted_python(
        script, policy=RestrictedWorkerPolicy(network="allow", limits=RestrictedWorkerLimits(wall_timeout_sec=60.0))
    )
    assert result.ok, result.to_dict()
    assert layer_status(result.isolation, "network_namespace") == "not_configured"
    assert layer_status(result.isolation, "python_socket_guard") == "not_configured"
    assert result.isolation["kernel_network_isolation"] is False


# ---------------------------------------------------------------------------
# No network
# ---------------------------------------------------------------------------


def test_kernel_network_namespace_blocks_loopback_connection(listener: socket.socket) -> None:
    _require_layer("network_namespace")
    port = listener.getsockname()[1]
    code = (
        "import socket\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.settimeout(5)\n"
        "try:\n"
        f"    s.connect(('127.0.0.1', {port}))\n"
        "    print('CONNECTED')\n"
        "except OSError as exc:\n"
        "    print('REFUSED', exc.errno)\n"
    )
    # Exec mode: the target is not run in the bootstrap interpreter, so only
    # the kernel layer can stop it.
    result = launch_restricted([sys.executable, "-I", "-B", "-c", code], policy=_policy())
    assert layer_status(result.isolation, "network_namespace") == LAYER_ACTIVE
    assert layer_status(result.isolation, "python_socket_guard") == "not_applicable"
    assert result.returncode == 0, result.to_dict()
    assert result.stdout.startswith("REFUSED"), result.stdout
    assert "CONNECTED" not in result.stdout
    assert _accepted_nothing(listener)


def test_python_socket_guard_refuses_socket_with_typed_reason(
    tmp_path: Path, listener: socket.socket
) -> None:
    port = listener.getsockname()[1]
    script = _script(
        tmp_path,
        "exfil.py",
        f"""
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", {port}))
        s.sendall(b"stolen")
        print("SENT")
        """,
    )
    result = launch_restricted_python(script, policy=_policy())
    assert layer_status(result.isolation, "python_socket_guard") == LAYER_ACTIVE
    assert result.failure_reason == "restricted_worker_network_denied", result.to_dict()
    assert result.network_attempts_blocked >= 1
    assert "SENT" not in result.stdout
    assert "PermissionError" in result.stderr
    assert "@@LIBREEVOLVE_RESTRICTED_WORKER" not in result.stderr
    assert _accepted_nothing(listener)


def test_python_socket_guard_also_blocks_name_resolution(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "dns.py",
        """
        import socket
        try:
            socket.getaddrinfo("example.invalid", 443)
        except PermissionError:
            print("BLOCKED")
        """,
    )
    result = launch_restricted_python(script, policy=_policy())
    assert result.ok, result.to_dict()
    assert result.stdout.strip() == "BLOCKED"
    assert result.network_attempts_blocked == 1


def test_required_network_isolation_fails_closed_or_runs_isolated(tmp_path: Path) -> None:
    marker = tmp_path / "candidate-ran.txt"
    code = f"open({str(marker)!r}, 'w').write('ran')"
    policy = RestrictedWorkerPolicy(
        require_network_isolation=True, limits=RestrictedWorkerLimits(wall_timeout_sec=60.0)
    )
    result = launch_restricted([sys.executable, "-I", "-B", "-c", code], policy=policy)
    if _probe_layer("network_namespace") == LAYER_ACTIVE:
        assert result.ok, result.to_dict()
        assert result.isolation["kernel_network_isolation"] is True
        assert marker.exists()
    else:
        assert result.failure_reason == "restricted_worker_network_isolation_unavailable"
        assert result.isolation["kernel_network_isolation"] is False
        assert not marker.exists(), "candidate must never start without required isolation"


# ---------------------------------------------------------------------------
# Resource limits
# ---------------------------------------------------------------------------


def test_cpu_time_loop_is_killed_with_typed_reason() -> None:
    _require_layer("rlimit_cpu", "windows_job_object")
    result = launch_restricted(
        [sys.executable, "-I", "-B", "-c", "while True:\n    pass\n"],
        policy=_policy(cpu_seconds=1, wall_timeout_sec=60.0),
    )
    assert result.failure_reason == "restricted_worker_cpu_time_exceeded", result.to_dict()
    assert result.timed_out is False
    assert result.elapsed_sec < 45.0


def test_memory_hog_is_refused_with_typed_reason(tmp_path: Path) -> None:
    _require_layer("rlimit_address_space", "windows_job_object")
    script = _script(
        tmp_path,
        "hog.py",
        """
        blob = bytearray(2 * 1024 ** 3)
        print("ALLOCATED", len(blob))
        """,
    )
    result = launch_restricted_python(script, policy=_policy(memory_bytes=256 * 1024**2))
    assert result.failure_reason == "restricted_worker_memory_exceeded", result.to_dict()
    assert "ALLOCATED" not in result.stdout


@pytest.mark.skipif(not POSIX, reason="RLIMIT_NOFILE is POSIX-only; Job Objects have no handle cap")
def test_open_file_limit_gives_typed_reason(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "files.py",
        """
        import os
        handles = [open(os.devnull) for _ in range(500)]
        print("OPENED", len(handles))
        """,
    )
    result = launch_restricted_python(script, policy=_policy(max_open_files=32))
    assert layer_status(result.isolation, "rlimit_open_files") == LAYER_ACTIVE
    assert result.failure_reason == "restricted_worker_open_files_exceeded", result.to_dict()
    assert "OPENED" not in result.stdout


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is unavailable on this platform")
def test_process_limit_blocks_fork_with_typed_reason(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "forker.py",
        """
        import os
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        print("FORKED")
        """,
    )
    result = launch_restricted_python(script, policy=_policy(max_processes=1))
    assert layer_status(result.isolation, "rlimit_processes") == LAYER_ACTIVE
    assert result.failure_reason == "restricted_worker_process_limit_exceeded", result.to_dict()
    assert "FORKED" not in result.stdout


@pytest.mark.skipif(not POSIX, reason="RLIMIT_FSIZE is POSIX-only")
def test_file_size_limit_gives_typed_reason(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "big.py",
        """
        import os
        with open(os.path.join(os.environ["TMPDIR"], "big.bin"), "wb") as handle:
            handle.write(b"x" * (4 * 1024 * 1024))
        print("WROTE")
        """,
    )
    result = launch_restricted_python(script, policy=_policy(max_file_bytes=64 * 1024))
    assert layer_status(result.isolation, "rlimit_file_size") == LAYER_ACTIVE
    assert result.failure_reason == "restricted_worker_file_size_exceeded", result.to_dict()
    assert "WROTE" not in result.stdout


def test_output_flood_is_cut_with_typed_reason() -> None:
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"
    result = launch_restricted(
        [sys.executable, "-I", "-B", "-c", code], policy=_policy(max_output_bytes=10_000)
    )
    assert result.failure_reason == "restricted_worker_output_exceeded", result.to_dict()
    assert result.stdout_truncated is True
    assert len(result.stdout) <= 10_000


def test_wall_timeout_kills_sleeper_with_typed_reason() -> None:
    result = launch_restricted(
        [sys.executable, "-I", "-B", "-c", "import time\ntime.sleep(120)\n"],
        policy=_policy(wall_timeout_sec=1.0),
    )
    assert result.failure_reason == "restricted_worker_wall_timeout", result.to_dict()
    assert result.timed_out is True
    assert result.elapsed_sec < 30.0


def test_plain_nonzero_exit_is_not_misreported_as_a_limit() -> None:
    result = launch_restricted([sys.executable, "-I", "-B", "-c", "raise SystemExit(7)"], policy=_policy())
    assert result.returncode == 7
    assert result.failure_reason == "restricted_worker_nonzero_exit"


def test_missing_executable_is_a_typed_spawn_error() -> None:
    result = launch_restricted(["libreevolve-no-such-binary-330"], policy=_policy())
    assert result.failure_reason == "restricted_worker_spawn_error"
    assert result.returncode is None
    assert "libreevolve-no-such-binary-330" in (result.spawn_error or "")


# ---------------------------------------------------------------------------
# Environment and private temporary directory
# ---------------------------------------------------------------------------


def test_environment_is_scrubbed_of_credentials() -> None:
    env = dict(os.environ)
    env.update(
        {
            "OPENAI_API_KEY": FAKE_SECRET,
            "GITHUB_TOKEN": FAKE_SECRET,
            "AWS_SECRET_ACCESS_KEY": FAKE_SECRET,
            "LIBREEVOLVE_HARMLESS": "visible",
            "LIBREEVOLVE_SNEAKY": f"Bearer {FAKE_SECRET}",
        }
    )
    code = "import json, os\nprint(json.dumps(dict(os.environ)))\n"
    policy = RestrictedWorkerPolicy(
        limits=RestrictedWorkerLimits(wall_timeout_sec=60.0),
        env_allowlist=("LIBREEVOLVE_HARMLESS", "LIBREEVOLVE_SNEAKY", "OPENAI_API_KEY"),
    )
    result = launch_restricted([sys.executable, "-I", "-B", "-c", code], policy=policy, env=env)
    assert result.ok, result.to_dict()
    child_env = json.loads(result.stdout)
    assert FAKE_SECRET not in result.stdout
    for name in ("OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "LIBREEVOLVE_SNEAKY"):
        assert name not in child_env
    assert child_env["LIBREEVOLVE_HARMLESS"] == "visible"
    home_key = "HOME"
    assert child_env[home_key] == child_env["TMPDIR"] == child_env["TEMP"] == child_env["TMP"]
    scrub = result.isolation["layers"]["environment_scrub"]
    assert scrub["dropped_credential_like"] >= 2
    assert "OPENAI_API_KEY" not in scrub["kept_names"]
    assert FAKE_SECRET not in json.dumps(result.isolation)


def test_scrub_environment_keeps_only_allowlisted_names() -> None:
    child, record = scrub_environment(
        {"PATH": "/bin", "SECRET_SAUCE": "x", "MY_VAR": "1", "OTHER": "2"},
        allowlist=("MY_VAR", "SECRET_SAUCE"),
    )
    assert child["PATH"] == "/bin"
    assert child["MY_VAR"] == "1"
    assert "SECRET_SAUCE" not in child
    assert "OTHER" not in child
    assert record["dropped_credential_like"] == 1
    assert record["dropped_not_allowlisted"] == 1


def test_each_launch_gets_a_private_tmpdir_that_is_removed(tmp_path: Path) -> None:
    writer = _script(
        tmp_path,
        "writer.py",
        """
        import os
        path = os.path.join(os.environ["TMPDIR"], "leak.txt")
        with open(path, "w") as handle:
            handle.write("task-a")
        print(os.environ["TMPDIR"])
        print(os.getcwd() == os.path.realpath(os.environ["TMPDIR"]))
        """,
    )
    first = launch_restricted_python(writer, policy=_policy())
    assert first.ok, first.to_dict()
    first_tmp, cwd_is_tmp = first.stdout.splitlines()
    assert cwd_is_tmp == "True"
    assert not Path(first_tmp).exists(), "private tmpdir must be removed after the launch"
    reader = _script(
        tmp_path,
        "reader.py",
        f"""
        import os
        print(os.path.exists({os.path.join(first_tmp, 'leak.txt')!r}))
        print(os.environ["TMPDIR"] != {first_tmp!r})
        """,
    )
    second = launch_restricted_python(reader, policy=_policy())
    assert second.ok, second.to_dict()
    assert second.stdout.split() == ["False", "True"]


# ---------------------------------------------------------------------------
# Policy validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cpu_seconds": 0},
        {"memory_bytes": 1024},
        {"max_open_files": 2},
        {"max_processes": True},
        {"max_output_bytes": 0},
        {"wall_timeout_sec": -1},
    ],
)
def test_invalid_limits_are_rejected(kwargs: dict) -> None:
    with pytest.raises(RestrictedWorkerConfigError):
        RestrictedWorkerLimits(**kwargs)


def test_invalid_policies_are_rejected() -> None:
    with pytest.raises(RestrictedWorkerConfigError):
        RestrictedWorkerPolicy(network="loopback")
    with pytest.raises(RestrictedWorkerConfigError):
        RestrictedWorkerPolicy(network="allow", require_network_isolation=True)
    with pytest.raises(RestrictedWorkerConfigError):
        RestrictedWorkerPolicy(env_allowlist=("BAD NAME",))
    with pytest.raises(RestrictedWorkerConfigError):
        launch_restricted([])


def test_failure_reasons_are_namespaced() -> None:
    assert all(reason.startswith("restricted_worker_") for reason in RESTRICTED_WORKER_FAILURE_REASONS)


# ---------------------------------------------------------------------------
# candidate_runner integration
# ---------------------------------------------------------------------------


def _executor(environment: dict) -> CandidateRunnerExecutor:
    languages = normalize_language_runners(
        [{"language": "python", "runner_command": ["{python}", "-I", "-B", "{primary}"]}]
    )
    builds = normalize_build_systems(
        [{"name": "restricted", "execution_environment": environment}]
    )
    return CandidateRunnerExecutor(languages, builds)


def _run_candidate(tmp_path: Path, code: str, environment: dict):
    executor = _executor(environment)
    workspace = CandidateWorkspace.from_code(code, "main.py")
    stage = {"language_runner": "python", "build_system": "restricted"}
    return executor.execute(
        workspace, stage, tmp_path / "candidate", timeout_sec=60.0, env=dict(os.environ)
    )


def test_candidate_runner_restricted_environment_records_isolation(tmp_path: Path) -> None:
    record = _run_candidate(
        tmp_path,
        "import os\nprint('ok', 'OPENAI_API_KEY' in os.environ)\n",
        {"type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT, "cpu_seconds": 30},
    )
    payload = record.to_dict()
    assert record.ok, payload
    assert payload["execution_environment"]["type"] == HOST_RESTRICTED_EXECUTION_ENVIRONMENT
    assert payload["execution_environment"]["security_sandbox"] is False
    runner = payload["runner"]
    assert runner["stdout"].strip() == "ok False"
    assert runner["isolation"]["schema"] == RESTRICTED_WORKER_ISOLATION_SCHEMA
    assert runner["isolation"]["layers"]["environment_scrub"]["status"] == LAYER_ACTIVE


def test_candidate_runner_restricted_limit_gives_typed_failure(tmp_path: Path) -> None:
    _require_layer("rlimit_cpu", "windows_job_object")
    record = _run_candidate(
        tmp_path,
        "while True:\n    pass\n",
        {"type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT, "cpu_seconds": 1},
    )
    assert record.failure_reason == "restricted_worker_cpu_time_exceeded", record.to_dict()


def test_restricted_environment_declaration_is_strict() -> None:
    normalized = normalize_execution_environment("env", {"type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT})
    assert normalized == {
        "type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT,
        "network": "none",
        "require_network_isolation": False,
        "cpu_seconds": 60,
        "memory_mb": 2048,
        "max_open_files": 256,
        "max_processes": None,
        "max_file_mb": 256,
        "max_output_mb": 8,
    }
    with pytest.raises(CandidateRunnerConfigError):
        normalize_execution_environment("env", {"type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT, "network": "host"})
    with pytest.raises(CandidateRunnerConfigError):
        normalize_execution_environment("env", {"type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT, "image": "x"})
    with pytest.raises(CandidateRunnerConfigError):
        normalize_execution_environment("env", {"type": "host_subprocess_v1", "cpu_seconds": 5})
