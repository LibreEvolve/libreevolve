"""Policy enforcement and telemetry for evaluator-spawned external commands.

Each enforcement test installs the policy in a fresh local Python runner
subprocess (the same shape an evaluator validator process has), runs a small
validator-like ``evaluate()`` body, and inspects the telemetry JSON the
runtime writes.  No network or model requests are made.  The policy is a
Python-level interposition boundary, not a security sandbox.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from libreevolve.core.external_command_policy import (
    EXTERNAL_COMMAND_POLICY_SCHEMA,
    EXTERNAL_COMMAND_TELEMETRY_SCHEMA,
    ExternalCommandBlocked,
    ExternalCommandPolicyError,
    ExternalCommandPolicyRuntime,
    _TrackedPid,
    _command_provenance,
    _safe_error_text,
    _safe_text,
    default_external_command_policy,
    external_command_policy_metadata,
    normalize_external_command_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT / "libreevolve" / "core" / "external_command_policy.py"

_RUNNER = """
import importlib.util
import json
import sys

module_path, policy_path, telemetry_path, body_path, result_path = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("_libreevolve_policy", module_path)
module = importlib.util.module_from_spec(spec)
# Register before exec so decorators that resolve the module (dataclasses) work.
sys.modules[spec.name] = module
spec.loader.exec_module(module)
with open(policy_path, encoding="utf-8") as handle:
    policy = json.load(handle)
with open(body_path, encoding="utf-8") as handle:
    body = handle.read()
module.install_external_command_policy(policy, telemetry_path)
namespace = {}
exec(compile(body, "validator.py", "exec"), namespace)
result = namespace["evaluate"]()
with open(result_path, "w", encoding="utf-8") as handle:
    json.dump(result, handle)
"""


def _run_validator(
    tmp_path: Path,
    body: str,
    policy: dict[str, object],
    *,
    timeout: float = 20.0,
) -> tuple[dict[str, object], dict[str, object]]:
    """Run ``body`` under ``policy`` in a fresh runner; return (result, telemetry)."""

    work = tmp_path / "runner"
    work.mkdir()
    policy_path = work / "policy.json"
    telemetry_path = work / "telemetry.json"
    body_path = work / "validator.py"
    result_path = work / "result.json"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    body_path.write_text(textwrap.dedent(body), encoding="utf-8")
    subprocess.run(
        [
            sys.executable,
            "-c",
            _RUNNER,
            str(MODULE_PATH),
            str(policy_path),
            str(telemetry_path),
            str(body_path),
            str(result_path),
        ],
        check=True,
        timeout=timeout,
        cwd=work,
    )
    result = json.loads(result_path.read_text(encoding="utf-8"))
    telemetry = json.loads(telemetry_path.read_text(encoding="utf-8"))
    return result, telemetry


def test_deny_mode_blocks_subprocess_with_bounded_diagnostic(tmp_path):
    marker = tmp_path / "launched"
    body = f"""
        import pathlib, subprocess, sys
        def evaluate():
            try:
                subprocess.run([sys.executable, '-c', 'print(1)'], check=True)
            except PermissionError as exc:
                pathlib.Path({str(marker)!r}).write_text(str(exc))
                return {{'blocked': True}}
            return {{'blocked': False}}
    """
    result, telemetry = _run_validator(tmp_path, body, {"mode": "deny"})

    assert result == {"blocked": True}
    assert telemetry["schema"] == EXTERNAL_COMMAND_TELEMETRY_SCHEMA
    assert telemetry["accounting"]["blocked_launches"] == 1
    assert telemetry["accounting"]["allowed_launches"] == 0
    event = telemetry["events"][0]
    assert event["api"] == "subprocess.Popen"
    assert event["decision"] == "blocked"
    assert event["reason"] == "policy_denied"
    assert event["command"]["absolute_path_retained"] is False
    assert "resolved_path" not in event["command"]
    assert "reason=policy_denied" in marker.read_text(encoding="utf-8")
    assert str(Path(sys.executable).parent) not in json.dumps(telemetry)
    assert telemetry["enforcement"]["os_security_sandbox"] == "unsupported"


def test_allowlist_runs_subprocess_but_denies_shell_entrypoints(tmp_path):
    body = """
        import os, subprocess, sys
        def evaluate():
            subprocess.run([sys.executable, '-c', 'pass'], check=True)
            blocked = 0
            for launch in (
                lambda: subprocess.run('echo shell', shell=True, check=True),
                lambda: os.system('echo shell'),
                lambda: os.popen('echo shell'),
            ):
                try:
                    launch()
                except PermissionError:
                    blocked += 1
            return {'blocked': blocked}
    """
    result, telemetry = _run_validator(
        tmp_path, body, {"mode": "allow", "command_allowlist": ["python*"]}
    )

    assert result == {"blocked": 3}
    assert telemetry["accounting"]["allowed_launches"] == 1
    assert telemetry["accounting"]["blocked_launches"] == 3
    assert {event["api"] for event in telemetry["events"]} == {
        "subprocess.Popen",
        "os.system",
        "os.popen",
    }
    shell_reasons = {
        event["reason"] for event in telemetry["events"] if event["decision"] == "blocked"
    }
    assert shell_reasons == {"shell_invocation_denied"}


def test_command_allowlist_blocks_unlisted_executable(tmp_path):
    body = """
        import subprocess
        def evaluate():
            try:
                subprocess.Popen(['permitted'], executable='not-permitted-fixture')
            except PermissionError:
                return {'blocked': True}
            return {'blocked': False}
    """
    result, telemetry = _run_validator(
        tmp_path, body, {"command_allowlist": ["permitted"]}
    )

    assert result == {"blocked": True}
    event = telemetry["events"][0]
    assert event["reason"] == "command_not_allowlisted"
    assert event["command"]["requested_basename"] == "not-permitted-fixture"


def test_authorizes_effective_executable_not_display_argv(tmp_path):
    body = """
        import subprocess, sys
        def evaluate():
            subprocess.run(['display-name', '-c', 'pass'], executable=sys.executable, check=True)
            return {'ran': True}
    """
    result, telemetry = _run_validator(
        tmp_path, body, {"command_allowlist": ["python*"]}
    )

    assert result == {"ran": True}
    event = telemetry["events"][0]
    assert event["command"]["requested_basename"].startswith("python")
    assert event["argv"]["requested_basename"] == "display-name"
    assert telemetry["accounting"]["allowed_launches"] == 1


def test_path_allowlist_denies_same_basename_elsewhere(tmp_path):
    denied = tmp_path / "untrusted" / Path(sys.executable).name
    body = f"""
        import subprocess
        def evaluate():
            try:
                subprocess.Popen([{str(denied)!r}, '-c', 'pass'])
            except PermissionError:
                return {{'blocked': True}}
            return {{'blocked': False}}
    """
    result, telemetry = _run_validator(
        tmp_path,
        body,
        {"path_allowlist": [str(Path(sys.executable).resolve())]},
    )

    assert result == {"blocked": True}
    assert telemetry["events"][0]["reason"] == "path_not_allowlisted"
    assert telemetry["accounting"]["blocked_launches"] == 1
    assert str(tmp_path) not in json.dumps(telemetry)


@pytest.mark.skipif(os.name != "posix", reason="child PATH environment resolution")
def test_child_environment_path_controls_authorization(tmp_path):
    trusted = tmp_path / "trusted"
    untrusted = tmp_path / "untrusted"
    for directory in (trusted, untrusted):
        directory.mkdir()
        tool = directory / "fixture-tool"
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
    body = f"""
        import subprocess
        def evaluate():
            ok = subprocess.run(['fixture-tool'], env={{'PATH': {str(trusted)!r}}}).returncode
            try:
                subprocess.run(['fixture-tool'], env={{'PATH': {str(untrusted)!r}}})
            except PermissionError:
                return {{'trusted_rc': ok, 'untrusted_blocked': True}}
            return {{'trusted_rc': ok, 'untrusted_blocked': False}}
    """
    result, telemetry = _run_validator(
        tmp_path, body, {"path_allowlist": [str(trusted / "*")]}
    )

    assert result == {"trusted_rc": 0, "untrusted_blocked": True}
    reasons = [event["reason"] for event in telemetry["events"]]
    assert reasons == ["allowed", "path_not_allowlisted"]
    assert str(tmp_path) not in json.dumps(telemetry)


def test_popen_close_fds_false_does_not_double_record_posix_spawn(tmp_path):
    body = """
        import subprocess, sys
        def evaluate():
            child = subprocess.Popen([sys.executable, '-c', 'pass'], close_fds=False)
            return {'returncode': child.wait()}
    """
    result, telemetry = _run_validator(
        tmp_path, body, {"mode": "allow", "command_allowlist": ["python*"]}
    )

    assert result == {"returncode": 0}
    assert telemetry["accounting"]["allowed_launches"] == 1
    assert telemetry["accounting"]["active_children_peak"] == 1
    assert [event["api"] for event in telemetry["events"]] == ["subprocess.Popen"]
    event = telemetry["events"][0]
    assert event["returncode"] == 0
    assert event["process_tree"]["root_pid"] == event["pid"]


def test_max_children_blocks_fanout_and_spawn_nowait_is_tracked(tmp_path):
    body = """
        import os, sys
        def evaluate():
            child = [sys.executable, '-c', 'import time; time.sleep(0.8)']
            os.spawnv(os.P_NOWAIT, sys.executable, child)
            try:
                os.spawnv(os.P_NOWAIT, sys.executable, child)
            except PermissionError:
                return {'second_blocked': True}
            return {'second_blocked': False}
    """
    result, telemetry = _run_validator(
        tmp_path,
        body,
        {"mode": "allow", "command_allowlist": ["python*"], "max_children": 1},
    )

    assert result == {"second_blocked": True}
    accounting = telemetry["accounting"]
    assert accounting["active_children_peak"] == 1
    assert accounting["allowed_launches"] == 1
    assert accounting["blocked_launches"] == 1
    assert not any(
        event["api"] in {"os.posix_spawn", "os.posix_spawnp"}
        for event in telemetry["events"]
    )
    assert any(
        event["api"] == "os.spawnv" and event["reason"] == "max_children_exceeded"
        for event in telemetry["events"]
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_child_timeout_kills_process_group(tmp_path):
    marker = tmp_path / "survived"
    child = (
        "import pathlib, time; time.sleep(0.8); "
        f"pathlib.Path({str(marker)!r}).write_text('survived')"
    )
    body = f"""
        import subprocess, sys, time
        def evaluate():
            subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=False)
            time.sleep(0.4)
            return {{'returned': True}}
    """
    result, telemetry = _run_validator(
        tmp_path,
        body,
        {"command_allowlist": ["python*"], "child_timeout_sec": 0.1},
    )

    assert result == {"returned": True}
    assert telemetry["accounting"]["timeout_count"] == 1
    event = telemetry["events"][0]
    assert event["timed_out"] is True
    assert event["timeout_cleanup"]["attempted"] is True
    assert event["timeout_cleanup"]["native_os_enforcement"] is True
    time.sleep(1.0)
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_runner_exit_cleanup_kills_child_after_validator_returns(tmp_path):
    marker = tmp_path / "survived-after-runner-exit"
    child = (
        "import pathlib, time; time.sleep(0.8); "
        f"pathlib.Path({str(marker)!r}).write_text('survived')"
    )
    body = f"""
        import subprocess, sys
        def evaluate():
            subprocess.Popen([sys.executable, '-c', {child!r}],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {{'returned': True}}
    """
    result, telemetry = _run_validator(
        tmp_path,
        body,
        # A long deadline: the watcher cannot reach it before the runner exits.
        {"command_allowlist": ["python*"], "child_timeout_sec": 30},
    )

    assert result == {"returned": True}
    assert telemetry["accounting"]["active_children"] == 0
    event = telemetry["events"][0]
    assert event["exit_cleanup_reason"] == "runner_exit"
    assert event["exit_cleanup"]["attempted"] is True
    time.sleep(1.0)
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_spawn_nowait_timeout_kills_descendant_processes(tmp_path):
    marker = tmp_path / "spawn-descendant-survived"
    grandchild = tmp_path / "grandchild.py"
    parent = tmp_path / "parent.py"
    grandchild.write_text(
        "import pathlib, sys, time; time.sleep(0.8); "
        "pathlib.Path(sys.argv[1]).write_text('survived')",
        encoding="utf-8",
    )
    parent.write_text(
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]]); "
        "time.sleep(10)",
        encoding="utf-8",
    )
    body = f"""
        import os, sys, time
        def evaluate():
            os.spawnv(os.P_NOWAIT, sys.executable,
                      [sys.executable, {str(parent)!r}, {str(grandchild)!r}, {str(marker)!r}])
            time.sleep(0.4)
            return {{'returned': True}}
    """
    result, telemetry = _run_validator(
        tmp_path,
        body,
        {"command_allowlist": ["python*"], "child_timeout_sec": 0.1},
    )

    assert result == {"returned": True}
    assert telemetry["accounting"]["timeout_count"] == 1
    event = next(item for item in telemetry["events"] if item["api"] == "os.spawnv")
    assert event["async_pid_tracking"] is True
    assert event["timed_out"] is True
    assert event["timeout_cleanup"]["native_os_enforcement"] is True
    time.sleep(1.0)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("call", "api"),
    [("ctypes.CDLL(None)", "CDLL"), ("ctypes.cdll.LoadLibrary(None)", "ctypes.cdll.LoadLibrary")],
)
def test_native_loader_is_interposed_under_deny(tmp_path, call, api):
    body = f"""
        import ctypes
        def evaluate():
            try:
                {call}
            except PermissionError:
                return {{'blocked': True}}
            return {{'blocked': False}}
    """
    result, telemetry = _run_validator(tmp_path, body, {"mode": "deny"})

    assert result == {"blocked": True}
    assert telemetry["accounting"]["blocked_launches"] == 1
    assert telemetry["events"][0]["api"] == api
    assert telemetry["enforcement"]["native_or_kernel_bypass"] == "unsupported"


def test_exec_allowed_event_is_flushed_before_runner_replacement(tmp_path):
    telemetry_path = tmp_path / "exec-telemetry.json"
    script = """
import importlib.util
import os
import sys
module_path, telemetry_path = sys.argv[1:3]
spec = importlib.util.spec_from_file_location("external_policy", module_path)
module = importlib.util.module_from_spec(spec)
# Register before exec so decorators that resolve the module (dataclasses) work.
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.install_external_command_policy(
    {"mode": "allow", "command_allowlist": ["python*"]}, telemetry_path
)
os.execv(sys.executable, [sys.executable, "-c", "pass"])
"""
    subprocess.run(
        [sys.executable, "-c", script, str(MODULE_PATH), str(telemetry_path)],
        check=True,
        timeout=20,
    )
    telemetry = json.loads(telemetry_path.read_text(encoding="utf-8"))
    event = telemetry["events"][0]
    assert event["api"] == "os.execv"
    assert event["exec_replaces_process"] is True
    assert event["decision"] == "allowed"


def test_telemetry_event_cap_counts_omitted_events():
    runtime = ExternalCommandPolicyRuntime(
        {"mode": "deny", "max_telemetry_events": 2}, None
    )
    for _ in range(5):
        with pytest.raises(ExternalCommandBlocked):
            runtime._authorize("subprocess.Popen", ["fixture"], shell=False)
    telemetry = runtime.telemetry()
    assert len(telemetry["events"]) == 2
    assert telemetry["omitted_event_count"] == 3
    assert telemetry["accounting"]["launch_attempts"] == 5
    assert telemetry["bounded"] is True


def test_diagnostics_redact_paths_and_credentials():
    # Obviously synthetic values; none is a real credential.
    diagnostics = [
        r"PermissionError: \\fileserver\share\private\tool.exe",
        "launch failed: Bearer fake-bearer-value",
        "launch failed: password=fakepassvalue api_secret=fakeapisecret "
        "AWS_SECRET_ACCESS_KEY=fakeawssecret",
        "AZURE_CLIENT_SECRET=fakeazurevalue",
        "GOOGLE_API_KEY=fake-google-api-value",
        "AWS_SESSION_TOKEN=fakesessionvalue",
        "-----BEGIN PRIVATE KEY-----\nfake-private-key-body\n"  # pragma: allowlist secret -- synthetic redaction fixture
        "-----END PRIVATE KEY-----",
    ]
    forbidden = [
        "private\\tool.exe",
        "fake-bearer-value",
        "fakepassvalue",
        "fakeapisecret",
        "fakeawssecret",
        "fakeazurevalue",
        "fake-google-api-value",
        "fakesessionvalue",
        "fake-private-key-body",
    ]
    for value in diagnostics:
        rendered = _safe_error_text(value)
        for secret in forbidden:
            assert secret not in rendered
    assert _safe_text(r"C:\private\tool.exe") == "[PATH_REDACTED]"
    assert _safe_text("/opt/private/tool") == "[PATH_REDACTED]"
    assert len(_safe_text("x" * 5000)) <= 500
    assert _command_provenance(r"C:\private\tool.exe")["requested_basename"] == "tool.exe"


def test_blocked_exception_message_is_redacted():
    blocked = ExternalCommandBlocked(
        {"api": "subprocess.Popen", "reason": "policy_denied", "requested_basename": "/opt/x/tool"}
    )
    assert isinstance(blocked, PermissionError)
    assert "/opt/x" not in str(blocked)
    assert "reason=policy_denied" in str(blocked)


def test_default_policy_is_observable_allow_without_shell():
    policy = default_external_command_policy()
    assert policy["schema"] == EXTERNAL_COMMAND_POLICY_SCHEMA
    assert policy["mode"] == "allow"
    assert policy["allow_shell"] is False
    assert normalize_external_command_policy(None) == policy


def test_normalize_accepts_aliases_and_deduplicates_rules():
    policy = normalize_external_command_policy(
        {
            "mode": " DENY ",
            "commands": ["python*", "python*", "tool"],
            "paths": ["/usr/bin/*"],
            "timeout_sec": 2,
            "max_processes": 3,
            "max_cpu_seconds": 5,
            "max_memory_bytes": 1 << 20,
            "telemetry_max_events": 8,
        }
    )
    assert policy["mode"] == "deny"
    assert policy["command_allowlist"] == ["python*", "tool"]
    assert policy["path_allowlist"] == ["/usr/bin/*"]
    assert policy["child_timeout_sec"] == 2.0
    assert policy["max_children"] == 3
    assert policy["cpu_seconds"] == 5
    assert policy["memory_bytes"] == 1 << 20
    assert policy["max_telemetry_events"] == 8
    assert not any(key in policy for key in ("commands", "paths", "timeout_sec"))


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        ("deny", "must be a mapping"),
        ({"unknown": True}, "unsupported fields"),
        ({"schema": "other.v1"}, ".schema"),
        ({"version": True}, ".version"),
        ({"version": 1.0}, ".version"),
        ({"version": 2}, ".version"),
        ({"mode": "audit"}, ".mode"),
        ({"command_allowlist": "python"}, "must be a list"),
        ({"command_allowlist": [""]}, "non-empty string"),
        ({"command_allowlist": ["a\nb"]}, "control characters"),
        ({"path_allowlist": ["x" * 513]}, "too long"),
        ({"allow_shell": "yes"}, ".allow_shell"),
        ({"max_children": 0}, ".max_children"),
        ({"max_children": True}, ".max_children"),
        ({"child_timeout_sec": 0}, ".child_timeout_sec"),
        ({"child_timeout_sec": True}, ".child_timeout_sec"),
        ({"cpu_seconds": -1}, ".cpu_seconds"),
        ({"memory_bytes": 1 << 41}, ".memory_bytes"),
        ({"max_telemetry_events": 2048}, ".max_telemetry_events"),
    ],
)
def test_normalize_rejects_malformed_policy(value, fragment):
    with pytest.raises(ExternalCommandPolicyError) as excinfo:
        normalize_external_command_policy(value)
    assert fragment in str(excinfo.value)


def test_stage_policy_inherits_evaluator_default():
    evaluator_policy = normalize_external_command_policy({"mode": "deny"})
    stage = normalize_external_command_policy(
        {"max_children": 1},
        default=evaluator_policy,
        field="stage bounded.external_command_policy",
    )
    assert stage["mode"] == "deny"
    assert stage["max_children"] == 1
    with pytest.raises(ExternalCommandPolicyError, match="stage bounded"):
        normalize_external_command_policy(
            {"bogus": 1},
            default=evaluator_policy,
            field="stage bounded.external_command_policy",
        )


def test_policy_metadata_hashes_rules_without_retaining_paths():
    metadata = external_command_policy_metadata(
        {"path_allowlist": ["/opt/private-tools/*"], "command_allowlist": ["python*"]}
    )
    rendered = json.dumps(metadata)
    assert "/opt/private-tools" not in rendered
    assert metadata["path_allowlist"]["count"] == 1
    assert metadata["path_allowlist"]["absolute_paths_retained"] is False
    assert len(metadata["command_allowlist"]["sha256"]) == 64
    assert metadata["enforcement"]["os_security_sandbox"] == "unsupported"
    assert metadata["resource_enforcement"]["child_timeout_sec"] == "not_configured"


def test_uninspectable_spawn_observation_remains_active(monkeypatch):
    tracker = _TrackedPid(os.getpid())
    original_read_text = Path.read_text

    def unreadable_procfs(path: Path, *args: object, **kwargs: object) -> str:
        if str(path).startswith("/proc/"):
            raise PermissionError("procfs unavailable")
        return original_read_text(path, *args, **kwargs)

    if hasattr(os, "waitid"):
        monkeypatch.setattr(os, "waitid", lambda *args, **kwargs: None)
    if os.name != "posix":
        monkeypatch.setattr(os, "kill", lambda *args, **kwargs: None)
    monkeypatch.setattr(Path, "read_text", unreadable_procfs)
    assert tracker.poll() is None
    assert tracker._finished is False
