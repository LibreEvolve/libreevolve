"""Offline coverage of plugin-output digests in saved run manifests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from libreevolve.core import loop, provenance
from libreevolve.plugins.base import PluginBase
from libreevolve.population.program import Program
from tests.core.test_loop_characterization import _FakeLLM, _config, _problem


_ARTIFACT = "plugin_artifacts/example/synthetic-private-label.dat"
_PAYLOAD = b"synthetic-private-payload\x00\xff"


def _write(root: Path, relative: str, data: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record(relative: str, data: bytes) -> dict[str, str | int]:
    return {"path_sha256": _sha(relative.encode("utf-8")), "sha256": _sha(data), "bytes": len(data)}


def test_manifest_hashes_final_bytes_without_recording_paths_or_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Writer(PluginBase):
        def on_run_start(self, run_dir: Path | None) -> None:
            assert run_dir is not None
            self.path = _write(run_dir, _ARTIFACT, b"unfinished")
            _write(run_dir, "unrelated.txt", b"not a plugin output")

        def on_run_end(self, best: Program | None) -> None:
            self.path.write_bytes(_PAYLOAD)

    config = _config(tmp_path, "plugin-hashes", max_generations=0)
    run_dir = Path(config.log_dir) / config.problem_name
    monkeypatch.setattr(loop, "build_llm", lambda _: _FakeLLM())
    loop.evolve(_problem(tmp_path), config, plugins=[Writer()])

    manifest_text = (run_dir / "manifest.json").read_text(encoding="utf-8")
    runtime = json.loads(manifest_text)["runtime"]
    assert runtime["status"] == "completed"
    inventory = runtime["plugins"]["artifact_hashes"]
    assert inventory["schema"] == "libreevolve.plugin_artifact_hashes.v1"
    assert inventory["files"] == [_record(_ARTIFACT, _PAYLOAD)]
    assert inventory["skipped"] == {}
    assert "synthetic-private-label" not in manifest_text
    assert "synthetic-private-payload" not in manifest_text

    replacement = b"X" * len(_PAYLOAD)
    _write(run_dir, _ARTIFACT, replacement)
    assert provenance.plugin_artifact_hashes(run_dir)["files"] == [_record(_ARTIFACT, replacement)]
    assert (run_dir / "manifest.json").read_text(encoding="utf-8") == manifest_text


def test_aborted_manifest_hashes_emitted_files_and_preserves_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = RuntimeError("synthetic stop")

    class Writer(PluginBase):
        def on_run_start(self, run_dir: Path | None) -> None:
            assert run_dir is not None
            _write(run_dir, _ARTIFACT, _PAYLOAD)
            raise stopped

    config = _config(tmp_path, "aborted-plugin-hashes", max_generations=0)
    run_dir = Path(config.log_dir) / config.problem_name
    monkeypatch.setattr(loop, "build_llm", lambda _: _FakeLLM())
    with pytest.raises(RuntimeError) as raised:
        loop.evolve(_problem(tmp_path), config, plugins=[Writer()])

    assert raised.value is stopped
    runtime = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]
    assert runtime["status"] == "aborted"
    assert runtime["plugins"]["artifact_hashes"]["files"] == [_record(_ARTIFACT, _PAYLOAD)]


def test_inventory_records_default_trajectory_exports_in_stable_order(tmp_path: Path) -> None:
    files = {
        "ttt_rl/trajectories_invalid.jsonl": b"invalid row\n",
        "ttt_rl/trajectories.jsonl": b"valid row\n",
        "plugin_artifacts/example/empty": b"",
    }
    for relative, data in files.items():
        _write(tmp_path, relative, data)
    _write(tmp_path, "ttt_rl/unrelated.txt", b"not a known trajectory export")
    inventory = provenance.plugin_artifact_hashes(tmp_path)
    assert inventory["files"] == sorted(
        (_record(relative, data) for relative, data in files.items()),
        key=lambda record: str(record["path_sha256"]),
    )
    assert inventory["skipped"] == {}


def test_inventory_does_not_read_linked_files(tmp_path: Path) -> None:
    outside = _write(tmp_path, "external/private.txt", b"not a plugin artifact")
    run = tmp_path / "run"
    directory = run / "plugin_artifacts"
    directory.mkdir(parents=True)
    try:
        (directory / "private-symlink").symlink_to(outside)
        (directory / "private-hardlink").hardlink_to(outside)
    except (NotImplementedError, OSError):
        pytest.skip("test filesystem does not support symbolic and hard links")

    inventory = provenance.plugin_artifact_hashes(run)
    assert inventory["files"] == []
    assert inventory["skipped"] == {"link_not_followed": 1, "shared_file": 1}
    assert "private" not in json.dumps(inventory)


def test_inventory_reports_byte_budget_without_hashing_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provenance, "_PLUGIN_ARTIFACT_MAX_BYTES", 4)
    prefix = "plugin_artifacts/example"
    _write(tmp_path, f"{prefix}/first", b"123")
    _write(tmp_path, f"{prefix}/second", b"456")
    inventory = provenance.plugin_artifact_hashes(tmp_path)
    assert inventory["files"] == [_record(f"{prefix}/first", b"123")]
    assert inventory["skipped"] == {"budget_exceeded": 1}


def test_inventory_hashes_complete_file_after_short_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX descriptor read simulation")
    from libreevolve.core import artifact_source_identity as identity

    _write(tmp_path, _ARTIFACT, _PAYLOAD)
    native_read = os.read
    monkeypatch.setattr(identity.os, "read", lambda fd, size: native_read(fd, min(size, 3)))
    inventory = provenance.plugin_artifact_hashes(tmp_path)
    assert inventory["files"] == [_record(_ARTIFACT, _PAYLOAD)]
    assert inventory["skipped"] == {}


def test_inventory_charges_bytes_read_before_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX descriptor read simulation")
    from libreevolve.core import artifact_source_identity as identity

    monkeypatch.setattr(provenance, "_PLUGIN_ARTIFACT_MAX_BYTES", 6)
    prefix = "plugin_artifacts/example"
    first = _write(tmp_path, f"{prefix}/first", b"1234")
    _write(tmp_path, f"{prefix}/second", b"4567")
    _write(tmp_path, f"{prefix}/third", b"890")
    first_inode = first.stat().st_ino
    native_read = os.read

    def fail_after_chunk(fd: int, size: int) -> bytes:
        if os.fstat(fd).st_ino == first_inode:
            if os.lseek(fd, 0, os.SEEK_CUR):
                raise OSError("simulated read failure")
            return native_read(fd, min(size, 3))
        return native_read(fd, size)

    monkeypatch.setattr(identity.os, "read", fail_after_chunk)
    inventory = provenance.plugin_artifact_hashes(tmp_path)
    assert inventory["files"] == [_record(f"{prefix}/third", b"890")]
    assert inventory["skipped"] == {"budget_exceeded": 1, "read_error": 1}


@pytest.mark.parametrize("abort", [False, True])
def test_deep_plugin_tree_preserves_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, abort: bool,
) -> None:
    directories: list[Path] = []
    stopped = RuntimeError("synthetic stop")

    class Writer(PluginBase):
        def on_run_start(self, run_dir: Path | None) -> None:
            assert run_dir is not None
            _write(run_dir, _ARTIFACT, _PAYLOAD)
            path = run_dir / "plugin_artifacts"
            for _ in range(1050):
                path = path / "a"
                path.mkdir()
                directories.append(path)
            if abort:
                raise stopped

    config = _config(tmp_path, "deep-plugin-hashes", max_generations=0)
    run_dir = Path(config.log_dir) / config.problem_name
    monkeypatch.setattr(loop, "build_llm", lambda _: _FakeLLM())
    try:
        if abort:
            with pytest.raises(RuntimeError) as raised:
                loop.evolve(_problem(tmp_path), config, plugins=[Writer()])
            assert raised.value is stopped
        else:
            loop.evolve(_problem(tmp_path), config, plugins=[Writer()])
        runtime = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]
        assert runtime["status"] == ("aborted" if abort else "completed")
        assert runtime["plugins"]["artifact_hashes"]["files"] == [_record(_ARTIFACT, _PAYLOAD)]
    finally:
        for path in reversed(directories):
            path.rmdir()
