"""Supported-API policy regressions; fake launchers never execute a child."""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

from libreevolve.core.external_command_policy import (
    ExternalCommandBlocked,
    ExternalCommandPolicyRuntime,
    _command_provenance,
    _path_rules_match,
)


class FakeProcess:
    pid = 123456789
    returncode = None

    def poll(self):
        return self.returncode


@pytest.fixture
def runtime(monkeypatch):
    runtime = ExternalCommandPolicyRuntime({"max_children": 1}, None)
    monkeypatch.setattr(runtime, "_watch_process", lambda *args: None)
    return runtime


@pytest.mark.parametrize("rule", ["/trusted/bin/tool", "/trusted/*/tool", r"C:\trusted\tool"])
def test_path_rule_never_falls_back_to_basename(rule):
    provenance = _command_provenance(["/untrusted/tool"])
    assert not _path_rules_match(provenance, [rule])


def test_path_rule_is_case_sensitive_on_posix():
    if os.name != "posix":
        pytest.skip("POSIX path semantics")
    assert not _path_rules_match(_command_provenance(["/Trusted/tool"]), ["/trusted/tool"])


@pytest.mark.parametrize("positional", [False, True])
def test_explicit_executable_is_authorized_before_launch(runtime, positional):
    runtime.policy["command_allowlist"] = ["permitted"]
    calls = []
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: calls.append((a, k)) or FakeProcess()
    with pytest.raises(ExternalCommandBlocked) as blocked:
        if positional:
            runtime._popen(["permitted"], -1, "denied")
        else:
            runtime._popen(["permitted"], executable="denied")
    assert blocked.value.diagnostic["reason"] == "command_not_allowlisted"
    assert calls == []
    assert runtime.telemetry()["accounting"]["blocked_launches"] == 1


def test_positional_shell_cannot_bypass_denial(runtime):
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: FakeProcess()
    with pytest.raises(ExternalCommandBlocked, match="shell_invocation_denied"):
        runtime._popen("echo test", -1, None, None, None, None, None, True, True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX child cwd/PATH resolution")
def test_child_cwd_and_environment_control_path_authorization(runtime, tmp_path):
    trusted = tmp_path / "trusted"
    untrusted = tmp_path / "untrusted"
    for directory in (trusted, untrusted):
        directory.mkdir()
        (directory / "tool").write_text("fixture, never executed")
        (directory / "tool").chmod(0o700)
    runtime.policy["path_allowlist"] = [str(trusted / "tool")]
    calls = []
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: calls.append((a, k)) or FakeProcess()
    with pytest.raises(ExternalCommandBlocked):
        runtime._popen(["tool"], cwd=untrusted, env={"PATH": "."})
    with pytest.raises(ExternalCommandBlocked):
        runtime._popen(["./tool"], cwd=untrusted)
    runtime._popen(["tool"], cwd=trusted, env={"PATH": "."})
    assert len(calls) == 1


def test_launch_slot_is_reserved_before_calling_launcher(runtime):
    entered = threading.Event()
    release = threading.Event()
    calls = []
    errors = []

    def launch(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return FakeProcess()

    runtime._originals[(subprocess, "Popen")] = launch

    def first():
        try:
            runtime._popen(["tool"])
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert entered.wait(3)
        with pytest.raises(ExternalCommandBlocked, match="max_children_exceeded"):
            runtime._popen(["tool"])
    finally:
        release.set()
        thread.join(4)
    assert not thread.is_alive()
    assert errors == []
    assert len(calls) == 1
    assert runtime.telemetry()["accounting"]["active_children_peak"] == 1


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_failed_launch_releases_reserved_slot(runtime, error):
    def fail(*args, **kwargs):
        raise error("synthetic launch failure")

    runtime._originals[(subprocess, "Popen")] = fail
    with pytest.raises(error):
        runtime._popen(["tool"])
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: FakeProcess()
    runtime._popen(["tool"])
    assert runtime.telemetry()["accounting"]["active_children"] == 1


@pytest.mark.parametrize("name", ["spawnv", "spawnvp", "spawnvpe", "posix_spawn", "posix_spawnp", "system"])
def test_os_launch_shares_pending_limit_with_popen(runtime, monkeypatch, name):
    import libreevolve.core.external_command_policy as policy_module

    entered = threading.Event()
    release = threading.Event()
    errors = []
    runtime.policy["allow_shell"] = True
    fake = FakeProcess()

    def launch(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return fake if name.startswith("spawn") else fake.pid

    runtime._originals[(os, name)] = launch
    monkeypatch.setattr(runtime, "_launch_posix_async_spawn", launch)
    monkeypatch.setattr(policy_module, "_TrackedPid", lambda *a, **k: fake)
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: fake
    if name.startswith("spawn"):
        args = (os.P_NOWAIT, "tool", ["tool"])
        if name.endswith("e"):
            args += ({"PATH": "."},)
    elif name.startswith("posix_spawn"):
        args = ("tool", ["tool"], {"PATH": "."})
    else:
        args = ("echo fixture",)

    def first():
        try:
            runtime._os_launch(name, args, {})
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert entered.wait(3)
        with pytest.raises(ExternalCommandBlocked, match="max_children_exceeded"):
            runtime._popen(["tool"])
    finally:
        release.set()
        thread.join(4)
    assert not thread.is_alive()
    assert errors == []
    assert runtime._pending_launches == 0


@pytest.mark.parametrize("name", ["spawnv", "posix_spawn", "system"])
@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_os_launch_failure_releases_slot(runtime, monkeypatch, name, error):
    runtime.policy["allow_shell"] = True

    def fail(*args, **kwargs):
        raise error("fixture")

    runtime._originals[(os, name)] = fail
    monkeypatch.setattr(runtime, "_launch_posix_async_spawn", fail)
    args = ((os.P_NOWAIT, "tool", ["tool"]) if name == "spawnv" else
            ("tool", ["tool"], {}) if name == "posix_spawn" else ("echo fixture",))
    with pytest.raises(error):
        runtime._os_launch(name, args, {})
    assert runtime._pending_launches == 0
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: FakeProcess()
    runtime._popen(["tool"])


def test_path_glob_accepts_only_matching_directory(runtime, tmp_path):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    tool = trusted / "tool"
    tool.write_text("never executed")
    runtime.policy["path_allowlist"] = [str(trusted / "*")]
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: FakeProcess()
    runtime._popen([str(tool)])
    assert runtime.telemetry()["accounting"]["allowed_launches"] == 1


def test_symlink_to_unallowlisted_target_is_denied(runtime, tmp_path):
    target = tmp_path / "other" / "tool"
    target.parent.mkdir()
    target.write_text("never executed")
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    link = trusted / "tool"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks not available")
    runtime.policy["path_allowlist"] = [str(link)]
    with pytest.raises(ExternalCommandBlocked, match="path_not_allowlisted"):
        runtime._popen([str(link)])


@pytest.mark.parametrize("name", ["spawnv", "spawnvp", "spawnvpe", "spawnlp", "spawnlpe"])
def test_async_spawn_launches_selected_file_not_display_argv(runtime, name):
    calls = []
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: calls.append((a, k)) or FakeProcess()
    args = (os.P_NOWAIT, "selected", ["display"]) if "v" in name else (os.P_NOWAIT, "selected", "display")
    if name.endswith("e"):
        args += ({"PATH": "."},)
    runtime._launch_posix_async_spawn(name, args, {})
    assert calls[0][1]["executable"] == ("selected" if "p" in name.removeprefix("spawn") else os.path.join(".", "selected"))


def test_finished_child_releases_capacity(runtime):
    first = FakeProcess()
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: first
    runtime._popen(["tool"])
    first.returncode = 0
    second = FakeProcess()
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: second
    runtime._popen(["tool"])
    assert runtime._process_refs[second.pid] is second
    assert runtime._pending_launches == 0


def test_execve_descriptor_fails_closed_under_restrictive_policy(runtime, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runtime.policy["path_allowlist"] = [str(tmp_path / "*")]
    calls = []
    runtime._originals[(os, "execve")] = lambda *a, **k: calls.append((a, k))
    with pytest.raises(ExternalCommandBlocked, match="executable_resolution_unsupported"):
        runtime._os_launch("execve", (3, ["display-name"], {}), {})
    assert calls == []
    assert runtime.telemetry()["events"][0]["command"]["resolution_status"] == "unsupported_file_descriptor"


@pytest.mark.parametrize("name", ["system", "popen"])
def test_shell_entrypoint_authorizes_shell_not_script_token(runtime, tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    runtime.policy["allow_shell"] = True
    runtime.policy["path_allowlist"] = [str(tmp_path / "*")]
    calls = []
    runtime._originals[(os, name)] = lambda *a, **k: calls.append((a, k))
    with pytest.raises(ExternalCommandBlocked, match="path_not_allowlisted"):
        runtime._os_launch(name, ("display-name arg",), {})
    assert calls == []


def test_native_relative_name_does_not_claim_path_resolution(runtime, monkeypatch, tmp_path):
    import ctypes

    monkeypatch.chdir(tmp_path)
    runtime.policy["path_allowlist"] = [str(tmp_path / "*")]
    calls = []
    # Register each actual patched attribute with monkeypatch first, so even
    # the LibraryLoader aliases are restored when this test exits.
    for name in ("CDLL", "WinDLL", "PyDLL"):
        if hasattr(ctypes, name):
            monkeypatch.setattr(ctypes, name, lambda *a, **k: calls.append((a, k)))
    for name in ("cdll", "pydll", "windll"):
        loader = getattr(ctypes, name, None)
        if loader is not None:
            monkeypatch.setattr(loader, "LoadLibrary", lambda *a, **k: calls.append((a, k)))
    runtime._patch_ctypes_loaders()
    with pytest.raises(ExternalCommandBlocked, match="executable_resolution_unsupported"):
        ctypes.CDLL("libfixture.so")
    with pytest.raises(ExternalCommandBlocked, match="executable_resolution_unsupported"):
        ctypes.cdll.LoadLibrary("libfixture.so")
    assert calls == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX literal basename semantics")
@pytest.mark.parametrize("selected", [r"/fixture/other\permitted", "/fixture/'permitted'", "/fixture/ permitted ", "/fixture/PERMITTED"])
def test_authorization_uses_raw_platform_basename(runtime, selected):
    runtime.policy["command_allowlist"] = ["permitted"]
    with pytest.raises(ExternalCommandBlocked, match="command_not_allowlisted"):
        runtime._popen([selected])


def test_os_popen_delegates_single_launch_accounting(runtime):
    runtime.policy["allow_shell"] = True
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: FakeProcess()
    runtime._originals[(os, "popen")] = lambda command: runtime._popen(command, shell=True)
    runtime._os_launch("popen", ("echo fixture",), {})
    telemetry = runtime.telemetry()
    assert telemetry["accounting"]["allowed_launches"] == 1
    assert telemetry["accounting"]["active_children"] == 1
    assert len(telemetry["events"]) == 2
    wrapper = next(event for event in telemetry["events"] if event["api"] == "os.popen")
    assert wrapper["accounting_role"] == "delegating_wrapper"


@pytest.mark.parametrize("api", ["popen", "spawnv"])
def test_watcher_start_failure_cleans_up_launched_child(runtime, monkeypatch, api):
    import libreevolve.core.external_command_policy as policy_module

    process = FakeProcess()
    monkeypatch.setattr(policy_module, "_TrackedPid", lambda *a, **k: process)
    cleanup = []

    def kill_tree(child):
        cleanup.append(child.pid)
        child.returncode = -1
        return {"attempted": True, "native_os_enforcement": True}

    def fail_start(thread):
        raise RuntimeError("synthetic thread start failure")

    process.wait = lambda timeout=None: process.returncode
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    monkeypatch.setattr(runtime, "_kill_tree", kill_tree)
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: process
    runtime._originals[(os, "spawnv")] = lambda *a, **k: process.pid
    monkeypatch.setattr(runtime, "_launch_posix_async_spawn", lambda *a, **k: process)
    with pytest.raises(RuntimeError, match="synthetic thread"):
        if api == "popen":
            runtime._popen(["tool"])
        else:
            runtime._os_launch("spawnv", (os.P_NOWAIT, "tool", ["tool"]), {})
    assert cleanup == [process.pid]
    assert process.returncode == -1
    assert runtime._pending_launches == 0
    assert runtime.telemetry()["accounting"]["active_children"] == 0
    assert runtime.telemetry()["accounting"]["launch_errors"] == 1


@pytest.mark.parametrize("api", ["popen", "spawnv"])
@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_postlaunch_registration_failure_keeps_cleanup_ownership(runtime, monkeypatch, api, error):
    import libreevolve.core.external_command_policy as policy_module

    process = FakeProcess()
    cleanup = []
    process.wait = lambda timeout=None: process.returncode
    monkeypatch.setattr(policy_module, "_TrackedPid", lambda *a, **k: process)

    def fail_registration(*args):
        raise error("synthetic registration failure")

    def kill_tree(child):
        cleanup.append(child.pid)
        child.returncode = -1
        return {"attempted": True, "native_os_enforcement": True}

    monkeypatch.setattr(runtime, "_assign_process_job", fail_registration)
    monkeypatch.setattr(runtime, "_kill_tree", kill_tree)
    monkeypatch.setattr(runtime, "_launch_posix_async_spawn", lambda *a, **k: process)
    runtime._originals[(subprocess, "Popen")] = lambda *a, **k: process
    runtime._originals[(os, "spawnv")] = lambda *a, **k: process.pid
    with pytest.raises(error, match="synthetic registration"):
        if api == "popen":
            runtime._popen(["tool"])
        else:
            runtime._os_launch("spawnv", (os.P_NOWAIT, "tool", ["tool"]), {})
    assert cleanup == [process.pid]
    assert process.returncode == -1
    telemetry = runtime.telemetry()
    assert runtime._pending_launches == 0
    assert telemetry["accounting"]["active_children"] == 0
    assert telemetry["accounting"]["launch_errors"] == 1


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_windows_tracker_initialization_failure_cleans_raw_handle(runtime, monkeypatch, failure):
    import libreevolve.core.external_command_policy as policy_module

    calls = []

    class NativeAdapter:
        def pid(self, handle):
            raise failure("synthetic GetProcessId failure")

        def kill(self, handle):
            calls.append(("kill", handle))

        def wait(self, handle, timeout):
            calls.append(("wait", handle, timeout))
            return 1

        def close_handle(self, handle):
            calls.append(("close", handle))

    runtime._windows_process_api = NativeAdapter()
    # Use a hashable module proxy and leave the real host os untouched.
    class WindowsOs:
        pass

    proxy = WindowsOs()
    proxy.__dict__.update(vars(os))
    proxy.name = "nt"
    monkeypatch.setattr(policy_module, "os", proxy)
    runtime._originals[(proxy, "spawnv")] = lambda *a, **k: 1234
    with pytest.raises(failure, match="synthetic GetProcessId"):
        runtime._os_launch("spawnv", (os.P_NOWAIT, "tool", ["tool"]), {})
    assert calls == [("kill", 1234), ("wait", 1234, 2.0), ("close", 1234)]
    assert runtime._pending_launches == 0
    event = runtime.telemetry()["events"][0]
    assert event["decision"] == "launch_error"
    assert event["launch_failure_cleanup"]["native_os_enforcement"] is True


def test_windows_registration_failure_closes_unreturned_spawn_handle(runtime, monkeypatch):
    import libreevolve.core.external_command_policy as policy_module

    class WindowsOs:
        pass

    proxy = WindowsOs()
    proxy.__dict__.update(vars(os))
    proxy.name = "nt"
    monkeypatch.setattr(policy_module, "os", proxy)
    calls = []

    class NativeAdapter:
        def pid(self, handle):
            return 123456789

        def kill(self, handle):
            calls.append(("kill", handle))

        def wait(self, handle, timeout):
            calls.append(("wait", handle))
            return 1

        def close_handle(self, handle):
            calls.append(("close", handle))

    runtime._windows_process_api = NativeAdapter()
    runtime._originals[(proxy, "spawnv")] = lambda *a, **k: 1234

    def fail_registration(*args):
        raise RuntimeError("synthetic registration failure")

    def kill_tree(process):
        process.kill()
        return {"attempted": True}

    monkeypatch.setattr(runtime, "_assign_process_job", fail_registration)
    monkeypatch.setattr(runtime, "_kill_tree", kill_tree)
    with pytest.raises(RuntimeError, match="synthetic registration"):
        runtime._os_launch("spawnv", (os.P_NOWAIT, "tool", ["tool"]), {})
    assert calls == [("kill", 1234), ("wait", 1234), ("close", 1234)]
    assert runtime._pending_launches == 0
    assert runtime.telemetry()["accounting"]["active_children"] == 0
