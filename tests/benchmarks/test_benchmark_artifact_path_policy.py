"""Host-independent path-shape policy for benchmark artifact records (#827).

Ported from ``libreevolve-experimental`` ``tests/test_benchmark_artifact_path_policy.py``
and widened to cover both Windows and POSIX grammars. Every input is a pure
string; no test depends on the host's own path semantics, and every rejection
is shown to happen before any filesystem call.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from libreevolve.problems.benchmarks import benchmark_hardening
from libreevolve.problems.benchmarks._evidence import resolve_artifact
from libreevolve.problems.benchmarks._path_policy import safe_relative_path

# (id, value): explicit ASCII ids keep xdist and Windows consoles happy.
REJECTED = [
    ("empty", ""),
    ("posix_absolute", "/tmp/artifact.json"),
    ("posix_root", "/"),
    ("posix_double_slash", "//server/share/artifact.json"),
    ("unc_backslash", "\\\\server\\share\\artifact.json"),
    ("unc_mixed", "\\\\server/share/artifact.json"),
    ("win_device_namespace", "\\\\.\\COM1"),
    ("win_verbatim_drive", "\\\\?\\C:\\secret.json"),
    ("win_verbatim_unc", "\\\\?\\UNC\\server\\share\\secret.json"),
    ("win_root_relative", "\\secret.json"),
    ("drive_forward", "C:/secret.json"),
    ("drive_backslash", "C:\\secret.json"),
    ("drive_relative", "C:secret.json"),
    ("drive_lower", "d:/secret.json"),
    ("drive_only", "C:"),
    ("parent", ".."),
    ("parent_leading", "../secret.json"),
    ("parent_nested_posix", "nested/../secret.json"),
    ("parent_nested_win", "nested\\..\\secret.json"),
    ("parent_mixed", "nested/..\\secret.json"),
    ("parent_trailing", "nested/.."),
    ("parent_win_leading", "..\\secret.json"),
    ("nul_middle", "artifact\x00.json"),
    ("nul_leading", "\x00artifact.json"),
    ("nul_trailing", "artifact.json\x00"),
    ("nul_component", "nested/\x00/artifact.json"),
]

ACCEPTED = [
    ("plain", "artifact.json"),
    ("nested_posix", "nested/artifact.json"),
    ("nested_win", "nested\\artifact.json"),
    ("nested_mixed", "nested\\sub/artifact.json"),
    ("dot_segment", "./nested//artifact.json"),
    ("double_dot_in_name", "nested/file..json"),
    ("dotdot_prefix_name", "..artifact.json"),
    ("tilde_literal", "~/artifact.json"),
]

NON_STRINGS = [
    ("none", None),
    ("bytes", b"artifact.json"),
    ("int", 7),
    ("list", ["artifact.json"]),
    ("pure_posix", PurePosixPath("artifact.json")),
    ("pure_windows", PureWindowsPath("artifact.json")),
]


@contextlib.contextmanager
def _no_filesystem(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail the test if anything in the block touches the filesystem."""

    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("path policy reached filesystem access")

    with monkeypatch.context() as patch:
        for name in ("resolve", "read_bytes", "exists", "is_file", "stat", "open"):
            patch.setattr(Path, name, forbidden)
        patch.setattr(os, "stat", forbidden)
        patch.setattr(os, "lstat", forbidden)
        yield


@pytest.mark.parametrize("value", [v for _, v in REJECTED], ids=[i for i, _ in REJECTED])
def test_safe_relative_path_rejects_absolute_and_traversal_grammars(value, monkeypatch):
    with _no_filesystem(monkeypatch):
        assert safe_relative_path(value) is None


@pytest.mark.parametrize("value", [v for _, v in NON_STRINGS], ids=[i for i, _ in NON_STRINGS])
def test_safe_relative_path_rejects_non_string_values(value, monkeypatch):
    with _no_filesystem(monkeypatch):
        assert safe_relative_path(value) is None


@pytest.mark.parametrize("value", [v for _, v in ACCEPTED], ids=[i for i, _ in ACCEPTED])
def test_safe_relative_path_accepts_relative_paths_under_both_grammars(value, monkeypatch):
    with _no_filesystem(monkeypatch):
        path = safe_relative_path(value)

    # The original spelling is kept; no sanitizing changes artifact identity.
    assert path == Path(value)
    assert not path.is_absolute()
    for pure in (PurePosixPath(value), PureWindowsPath(value)):
        assert not pure.is_absolute()
        assert not pure.anchor
        assert ".." not in pure.parts


@pytest.mark.parametrize("value", [v for _, v in REJECTED], ids=[i for i, _ in REJECTED])
def test_resolve_artifact_rejects_before_touching_the_root(value, tmp_path, monkeypatch):
    # resolve_artifact is the disk gate every certifier uses; an unsafe shape
    # must not even resolve the artifact root.
    root = tmp_path / "root"
    root.mkdir()
    with _no_filesystem(monkeypatch):
        assert resolve_artifact(root, value) is None


def test_resolve_artifact_still_resolves_a_safe_relative_file(tmp_path):
    target = tmp_path / "nested" / "artifact.json"
    target.parent.mkdir()
    target.write_bytes(b"{}")
    for spelling in ("nested/artifact.json", "./nested//artifact.json"):
        assert resolve_artifact(tmp_path, spelling) == target.resolve()


def test_resolve_artifact_refuses_a_link_out_of_the_root(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"{}")
    root = tmp_path / "root"
    root.mkdir()
    link = root / "escape.json"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this host")
    assert safe_relative_path("escape.json") is not None
    assert resolve_artifact(root, "escape.json") is None


def test_hardening_reuses_the_shared_policy():
    # Callers import the one shared helper, so a fix lands everywhere at once.
    assert benchmark_hardening.safe_relative_path is safe_relative_path
