from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from libreevolve.core import candidate_toolchain as ct
from libreevolve.core.candidate_toolchain import (
    BuildInputsError,
    CANDIDATE_BUILD_INPUTS_SCHEMA,
    C_TOOLCHAIN_LOCK_SCHEMA,
    OCI_IMAGE_LOCK_SCHEMA,
    parse_candidate_build_inputs,
    parse_toolchain_lock,
    probe_toolchain,
    toolchain_version_output_sha256,
    verify_candidate_build_inputs,
)


C_LOCK = (
    f"schema={C_TOOLCHAIN_LOCK_SCHEMA}\n"
    "language_standard=c11\n"
    "optimization=-O2\n"
    "source=solution.c\n"
    "output=program.exe\n"
    "external_dependencies=none\n"
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _oci_lock() -> str:
    digest = _sha(b"fictional image manifest")
    return (
        f"schema={OCI_IMAGE_LOCK_SCHEMA}\n"
        f"image=docker.io/library/python@sha256:{digest}\n"
        "image_version=3.12-alpine\n"
        "manifest_source=imagetools-inspect\n"
        "manifest_checked_at=2026-07-13\n"
    )


def _c_workspace(tmp_path: Path, lock_text: str = C_LOCK) -> tuple[Path, dict]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "solution.c").write_bytes(b"int main(void) { return 0; }\n")
    (workspace / "toolchain.lock").write_bytes(lock_text.encode("utf-8"))
    spec = {
        "schema": CANDIDATE_BUILD_INPUTS_SCHEMA,
        "language": {"family": "c", "version": "c11"},
        "toolchain": {
            "candidates": ["clang", "gcc", "cc"],
            "version_command": ["{toolchain}", "--version"],
        },
        "dependency_lock_sha256": {
            "toolchain.lock": _sha(lock_text.encode("utf-8")),
        },
        "toolchain_lock": "toolchain.lock",
    }
    return workspace, spec


# -- declaration parsing ---------------------------------------------------


def test_parse_valid_declaration_round_trips(tmp_path):
    _, spec = _c_workspace(tmp_path)
    inputs = parse_candidate_build_inputs(spec)
    assert inputs.language.family == "c"
    assert inputs.toolchain is not None
    assert inputs.toolchain.candidates == ("clang", "gcc", "cc")
    assert inputs.toolchain.pin_enforcement_configured is False
    assert inputs.to_dict() == {
        **spec,
        "toolchain": {
            **spec["toolchain"],
            "executable_sha256": None,
            "version_output_sha256": None,
        },
    }
    assert parse_candidate_build_inputs(inputs.to_dict()) == inputs


def test_version_command_defaults_and_paths_normalize():
    digest = _sha(b"x")
    inputs = parse_candidate_build_inputs(
        {
            "schema": CANDIDATE_BUILD_INPUTS_SCHEMA,
            "language": {"family": "python", "version": "3.12"},
            "toolchain": {"candidates": ["python"]},
            "dependency_lock_sha256": {"locks/b.lock": digest, "a.lock": digest},
        }
    )
    assert inputs.toolchain.version_command == ("{toolchain}", "--version")
    assert [path for path, _ in inputs.dependency_lock_sha256] == [
        "a.lock",
        "locks/b.lock",
    ]


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda s: s.update(schema="language-build-input/v1"), "schema must be"),
        (lambda s: s.update(extra=1), "unsupported fields"),
        (lambda s: s["language"].pop("version"), "exactly family and version"),
        (lambda s: s["language"].update(family="c lang"), "language.family"),
        (lambda s: s["language"].update(version=""), "language.version"),
        (lambda s: s["toolchain"].update(candidates=[]), "nonempty list"),
        (lambda s: s["toolchain"].update(candidates=["/usr/bin/gcc"]), "bare executable"),
        (lambda s: s["toolchain"].update(candidates=["..\\gcc"]), "bare executable"),
        (lambda s: s["toolchain"].update(candidates=["-gcc"]), "bare executable"),
        (lambda s: s["toolchain"].update(candidates=["gcc", "gcc"]), "duplicates"),
        (lambda s: s["toolchain"].update(version_command=["gcc", "--version"]), "beginning with"),
        (lambda s: s["toolchain"].update(version_command=["{toolchain}", ""]), "nonempty literal"),
        (lambda s: s["toolchain"].update(version_command=["{toolchain}", "{toolchain}"]), "nonempty literal"),
        (lambda s: s["toolchain"].update(executable_sha256="ABC"), "64 lowercase"),
        (lambda s: s["toolchain"].update(shell=True), "toolchain has unsupported"),
        (lambda s: s["dependency_lock_sha256"].update({"../x.lock": "0" * 64}), "safe candidate path"),
        (lambda s: s["dependency_lock_sha256"].update({"/abs.lock": "0" * 64}), "safe candidate path"),
        (lambda s: s["dependency_lock_sha256"].update({"x.lock": "0" * 63}), "64 lowercase"),
        (lambda s: s.update(dependency_lock_sha256=[]), "must map"),
        (lambda s: s.update(toolchain_lock="other.lock"), "also be pinned"),
        (lambda s: (s.pop("toolchain"), s.pop("toolchain_lock"), s.update(dependency_lock_sha256={})), "toolchain or at least one"),
    ],
)
def test_parse_rejects_malformed_declarations(tmp_path, mutate, message):
    _, spec = _c_workspace(tmp_path)
    mutate(spec)
    with pytest.raises(BuildInputsError, match=message):
        parse_candidate_build_inputs(spec)


def test_parse_rejects_non_mapping():
    with pytest.raises(BuildInputsError, match="JSON object"):
        parse_candidate_build_inputs(["not", "a", "mapping"])


# -- toolchain.lock parsing ------------------------------------------------


def test_parse_c_lock_with_comments_and_crlf():
    lock = parse_toolchain_lock("# pinned build flags\r\n\r\n" + C_LOCK.replace("\n", "\r\n"))
    assert lock.schema == C_TOOLCHAIN_LOCK_SCHEMA
    assert lock.get("language_standard") == "c11"
    assert lock.to_dict()["output"] == "program.exe"


def test_parse_oci_lock_requires_digest_pinned_image():
    lock = parse_toolchain_lock(_oci_lock())
    assert lock.schema == OCI_IMAGE_LOCK_SCHEMA
    unpinned = _oci_lock().replace(
        lock.get("image"), "docker.io/library/python:3.12"
    )
    with pytest.raises(BuildInputsError, match="digest pinned"):
        parse_toolchain_lock(unpinned)


@pytest.mark.parametrize(
    "text, message",
    [
        ("language_standard=c11\n", "begin with schema"),
        ("schema=libreevolve.unknown.v1\n", "schema must be one of"),
        (C_LOCK + "extra=1\n", "unsupported=\\['extra'\\]"),
        (C_LOCK.replace("output=program.exe\n", ""), "missing=\\['output'\\]"),
        (C_LOCK + "optimization=-O3\n", "repeats key"),
        (C_LOCK.replace("c11", "gnu11"), "language_standard must be"),
        (C_LOCK.replace("-O2", "-Ofast"), "optimization must be"),
        (C_LOCK.replace("program.exe", "solution.c"), "must differ"),
        (C_LOCK.replace("output=program.exe", "output=../program.exe"), "safe candidate path"),
        (C_LOCK.replace("=none", "=libm"), "external_dependencies"),
        (C_LOCK.replace("optimization=-O2", "optimization -O2"), "key=value"),
        (C_LOCK.replace("-O2", "-O2 -g"), "without whitespace"),
    ],
)
def test_parse_lock_rejects_malformed_text(text, message):
    with pytest.raises(BuildInputsError, match=message):
        parse_toolchain_lock(text)


def test_parse_oci_lock_rejects_bad_date():
    with pytest.raises(BuildInputsError, match="YYYY-MM-DD"):
        parse_toolchain_lock(_oci_lock().replace("2026-07-13", "July"))


# -- workspace verification ------------------------------------------------


def test_verify_matching_c_workspace(tmp_path):
    workspace, spec = _c_workspace(tmp_path)
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    assert result.ok is True
    assert result.toolchain_lock is not None
    assert result.toolchain_lock.get("source") == "solution.c"
    record = result.to_dict()
    assert record["schema"] == ct.VERIFICATION_SCHEMA
    assert record["dependency_locks"][0]["status"] == "match"
    assert record["toolchain_probe"] is None
    json.dumps(record, allow_nan=False)


def test_verify_detects_lock_byte_drift(tmp_path):
    workspace, spec = _c_workspace(tmp_path)
    (workspace / "toolchain.lock").write_text(C_LOCK.replace("-O2", "-O3"), encoding="utf-8")
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    assert result.ok is False
    assert result.dependency_locks[0].status == ct.LOCK_MISMATCH
    assert result.toolchain_lock is None
    assert "not verified: mismatch" in result.toolchain_lock_error


def test_verify_reports_missing_and_directory_locks(tmp_path):
    workspace, spec = _c_workspace(tmp_path)
    (workspace / "deps").mkdir()
    spec["dependency_lock_sha256"]["deps"] = "0" * 64
    spec["dependency_lock_sha256"]["absent.lock"] = "0" * 64
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    statuses = {r.path: r.status for r in result.dependency_locks}
    assert statuses == {
        "absent.lock": ct.LOCK_MISSING,
        "deps": ct.LOCK_NOT_REGULAR,
        "toolchain.lock": ct.LOCK_MATCH,
    }
    assert result.ok is False


def test_verify_rejects_oversized_lock(tmp_path, monkeypatch):
    workspace, spec = _c_workspace(tmp_path)
    monkeypatch.setattr(ct, "MAX_LOCK_FILE_BYTES", 8)
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    assert result.dependency_locks[0].status == ct.LOCK_TOO_LARGE


def test_verify_rejects_symlinked_lock(tmp_path):
    workspace, spec = _c_workspace(tmp_path)
    outside = tmp_path / "outside.lock"
    outside.write_text(C_LOCK, encoding="utf-8")
    (workspace / "toolchain.lock").unlink()
    try:
        os.symlink(outside, workspace / "toolchain.lock")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    assert result.dependency_locks[0].status == ct.LOCK_LINK
    assert result.dependency_locks[0].actual_sha256 is None


def test_verify_rejects_lock_contradicting_language(tmp_path):
    workspace, spec = _c_workspace(tmp_path)
    spec["language"]["version"] = "c17"
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    assert result.ok is False
    assert "language_standard" in result.toolchain_lock_error


def test_verify_rejects_malformed_pinned_lock(tmp_path):
    bad = C_LOCK.replace("=none", "=libm")
    workspace, spec = _c_workspace(tmp_path, bad)
    result = verify_candidate_build_inputs(
        workspace, parse_candidate_build_inputs(spec)
    )
    assert result.dependency_locks_match is True
    assert result.ok is False
    assert "external_dependencies" in result.toolchain_lock_error


def test_verify_oci_lock_for_python_family(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    lock = _oci_lock().encode("utf-8")
    (workspace / "toolchain.lock").write_bytes(lock)
    inputs = parse_candidate_build_inputs(
        {
            "schema": CANDIDATE_BUILD_INPUTS_SCHEMA,
            "language": {"family": "python", "version": "3.12"},
            "dependency_lock_sha256": {"toolchain.lock": _sha(lock)},
            "toolchain_lock": "toolchain.lock",
        }
    )
    result = verify_candidate_build_inputs(workspace, inputs)
    assert result.ok is True
    assert result.toolchain_lock.schema == OCI_IMAGE_LOCK_SCHEMA


def test_verify_requires_workspace_directory(tmp_path):
    _, spec = _c_workspace(tmp_path)
    with pytest.raises(BuildInputsError, match="workspace root"):
        verify_candidate_build_inputs(
            tmp_path / "missing", parse_candidate_build_inputs(spec)
        )


# -- toolchain identity ----------------------------------------------------


def test_version_output_hash_is_newline_portable():
    assert toolchain_version_output_sha256("gcc 1\r\nx\r", "") == (
        toolchain_version_output_sha256("gcc 1\nx\n", "")
    )
    assert toolchain_version_output_sha256("a", "") != (
        toolchain_version_output_sha256("", "a")
    )


def _fake_toolchain(tmp_path: Path) -> Path:
    executable = tmp_path / "bin" / "fakecc"
    executable.parent.mkdir()
    executable.write_bytes(b"fictional compiler bytes")
    return executable


def test_probe_selects_first_resolvable_candidate(tmp_path):
    executable = _fake_toolchain(tmp_path)
    calls = []

    def which(name, path=None):
        return str(executable) if name == "fakecc" else None

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, b"fakecc 1.0\r\n", b"")

    spec = parse_candidate_build_inputs(
        {
            "schema": CANDIDATE_BUILD_INPUTS_SCHEMA,
            "language": {"family": "c", "version": "c11"},
            "toolchain": {
                "candidates": ["clang", "fakecc"],
                "version_command": ["{toolchain}", "--version"],
                "executable_sha256": _sha(b"fictional compiler bytes"),
                "version_output_sha256": toolchain_version_output_sha256(
                    "fakecc 1.0\n", ""
                ),
            },
        }
    ).toolchain
    probe = probe_toolchain(spec, which=which, run=run, env={"PATH": "p"})
    assert probe.ok is True
    assert probe.selected_candidate_index == 1
    assert probe.selected_candidate_basename == "fakecc"
    assert probe.executable_pin_match is True
    assert probe.version_output_pin_match is True
    command, kwargs = calls[0]
    assert command == [str(executable), "--version"]
    assert kwargs["shell"] is False
    assert kwargs["env"] == {"PATH": "p"}
    record = probe.to_dict()
    assert str(tmp_path) not in json.dumps(record)


def test_probe_reports_pin_mismatch_and_failures(tmp_path):
    executable = _fake_toolchain(tmp_path)
    spec = ct.ToolchainSpec(
        candidates=("fakecc",),
        version_command=("{toolchain}", "-v"),
        executable_sha256="0" * 64,
    )

    def which(name, path=None):
        return str(executable)

    def ok_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, b"", b"")

    mismatch = probe_toolchain(spec, which=which, run=ok_run)
    assert mismatch.executable_pin_match is False and mismatch.ok is False

    def failing_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 3, b"", b"bad flag")

    plain = ct.ToolchainSpec(candidates=("fakecc",), version_command=("{toolchain}",))
    failed = probe_toolchain(plain, which=which, run=failing_run)
    assert failed.error == "candidate_toolchain_probe_failed"

    def timeout_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    timed_out = probe_toolchain(plain, which=which, run=timeout_run, timeout_sec=0.5)
    assert timed_out.error == "candidate_toolchain_probe_timeout"

    unresolved = probe_toolchain(plain, which=lambda name, path=None: None, run=ok_run)
    assert unresolved.selection_status == "unresolved" and not unresolved.ok

    with pytest.raises(BuildInputsError, match="positive"):
        probe_toolchain(plain, which=which, run=ok_run, timeout_sec=0)


def test_probe_runs_real_interpreter_version_command():
    executable = Path(sys.executable)
    name = executable.stem if os.name == "nt" else executable.name
    env = {"PATH": str(executable.parent)}
    for key in ("SYSTEMROOT", "PATHEXT"):
        if key in os.environ:
            env[key] = os.environ[key]
    spec = ct.ToolchainSpec(candidates=(name,), version_command=("{toolchain}", "--version"))
    probe = probe_toolchain(spec, env=env, timeout_sec=60)
    assert probe.ok is True, probe
    assert probe.returncode == 0
    assert len(probe.executable_sha256) == 64
    repeat = probe_toolchain(spec, env=env, timeout_sec=60)
    assert repeat.version_output_sha256 == probe.version_output_sha256


def test_verify_probe_requires_declared_toolchain(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.lock").write_bytes(b"a")
    inputs = parse_candidate_build_inputs(
        {
            "schema": CANDIDATE_BUILD_INPUTS_SCHEMA,
            "language": {"family": "c", "version": "c11"},
            "dependency_lock_sha256": {"a.lock": _sha(b"a")},
        }
    )
    with pytest.raises(BuildInputsError, match="no toolchain"):
        verify_candidate_build_inputs(workspace, inputs, probe=True)


def test_verify_folds_probe_into_ok(tmp_path):
    workspace, spec = _c_workspace(tmp_path)
    result = verify_candidate_build_inputs(
        workspace,
        parse_candidate_build_inputs(spec),
        probe=True,
        which=lambda name, path=None: None,
    )
    assert result.dependency_locks_match is True
    assert result.probe.selection_status == "unresolved"
    assert result.ok is False


# -- command line ----------------------------------------------------------


def test_cli_exit_codes(tmp_path, capsys):
    workspace, spec = _c_workspace(tmp_path)
    spec_path = tmp_path / "build_inputs.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    assert ct.main([str(workspace), str(spec_path)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["ok"] is True

    (workspace / "toolchain.lock").write_text("drift", encoding="utf-8")
    assert ct.main([str(workspace), str(spec_path)]) == 1
    assert json.loads(capsys.readouterr().out)["dependency_locks_match"] is False

    spec_path.write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    assert ct.main([str(workspace), str(spec_path)]) == 2
    assert "duplicate" in capsys.readouterr().err
