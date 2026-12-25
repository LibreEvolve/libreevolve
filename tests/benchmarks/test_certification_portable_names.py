"""Nonportable artifact names are refused before any filesystem access (#827).

Ported from ``libreevolve-experimental`` ``tests/test_certification_portable_names.py``
and adapted to main's :func:`certify_result` API (#796): the experimental
inventory helpers do not exist here, so each name is cited through a
``libreevolve.result_claim.v1`` claim instead. Host-independent: no device,
stream or unportable file is ever created or opened.
"""

from __future__ import annotations

import contextlib
import hashlib
import ntpath
import os
from collections.abc import Iterator
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest

from libreevolve.problems.benchmarks import benchmark_hardening
from libreevolve.problems.benchmarks._evidence import hash_file, resolve_artifact
from libreevolve.problems.benchmarks._path_policy import safe_relative_path
from libreevolve.problems.benchmarks.result_certification import CLAIM_SCHEMA, certify_result
from tests import _benchmark_evidence_fixtures as fx

UNSAFE_NAMES = [
    # Windows device stems, case variants, extensions and space aliases.
    "CON", "nul.json", "aux .json", "PRN/data.json", "COM1.txt",
    "COM¹.txt", "LPT².txt", "LPT³.txt", "CONIN$", "CONOUT$",
    "nested/NUL/file.json", "nested\\NUL\\file.json",
    "nested/cOn.tar.gz", "nested/AuX  .txt", "nested/conin$.json", "nested/CoNoUt$.txt",
    "lpt9", "Com9.log", "nested/prn",
    # NTFS alternate data streams.
    "file.json:stream", "file.json::$DATA", "nested/file.json:Zone.Identifier",
    # Trailing dots and spaces, which Windows silently strips.
    "nested/file.", "nested/file ", "trailing.", "trailing ",
    "nested/.. /file.json", "nested\\.. \\file.json", "nested/. /file.json",
    # Characters reserved by Windows.
    "file<.json", "file>.json", 'file".json', "file|.json", "file?.json", "file*.json",
    # Control characters and lone surrogates.
    "file\x01.json", "file\n.json", "file\r.json", "file\t.json", "file\x1f.json",
    "file\ud800.json", "file\udcff.json", "nested/\udbff/file.json",
]
UNSAFE_IDS = [f"unsafe{index:02d}" for index in range(len(UNSAFE_NAMES))]

SAFE_NAMES = [
    "résult.json", "résult.json", "nested/file..json", "COM10.txt", "null.json",
    "nested\\artifact.json", "COM0.txt", "LPT10.txt", "COM⁴.txt", "console.json",
    "CONIN$x.txt", "\U0001f4c4.json", "./nested//artifact.json", "nested\\sub/artifact.json",
]
SAFE_IDS = [f"safe{index:02d}" for index in range(len(SAFE_NAMES))]

OTHER_VALID = [".hidden", "nested/file name.json", " leading.json", "file\x7f.json", "file\x85.json"]


@contextlib.contextmanager
def _no_filesystem(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail the test if anything in the block touches the filesystem."""

    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("nonportable path reached filesystem access")

    with monkeypatch.context() as patch:
        for name in ("resolve", "read_bytes", "exists", "is_file", "stat", "open"):
            patch.setattr(Path, name, forbidden)
        patch.setattr(os, "stat", forbidden)
        patch.setattr(os, "lstat", forbidden)
        yield


def _strassen_bytes() -> bytes:
    return (fx.STRASSEN_BUNDLE_DIR / "algorithm.json").read_bytes()


def _claim(decomposition_path: str, artifacts: dict[str, str]) -> dict[str, Any]:
    return {
        "schema": CLAIM_SCHEMA,
        "claim_id": "portable-name-probe",
        "kind": "matrix_decomposition",
        "evidence_tier": "fixture",
        "decomposition_path": decomposition_path,
        "expected_shape": [2, 2, 2],
        "claimed_rank": 7,
        "artifacts": artifacts,
    }


def _safe_claim(root: Path) -> dict[str, Any]:
    """A certifiable claim whose one artifact sorts in the middle of the matrix."""

    target = root / "m" / "algorithm.json"
    target.parent.mkdir(parents=True)
    target.write_bytes(_strassen_bytes())
    return _claim("m/algorithm.json", {"m/algorithm.json": hash_file(target)})


def test_safe_claim_is_certified(tmp_path):
    # Control: without the unsafe entry, the same claim certifies.
    assert certify_result(_safe_claim(tmp_path), tmp_path).certified


@pytest.mark.parametrize("name", UNSAFE_NAMES, ids=UNSAFE_IDS)
def test_nonportable_names_are_rejected_by_the_shared_policy(name, monkeypatch):
    with _no_filesystem(monkeypatch):
        assert safe_relative_path(name) is None


@pytest.mark.parametrize("name", UNSAFE_NAMES, ids=UNSAFE_IDS)
def test_nonportable_artifact_names_rejected_before_filesystem_access(name, tmp_path, monkeypatch):
    # The claim also declares a real, safe artifact. Some unsafe names sort
    # before it and some after, so this also proves that no declared artifact
    # is resolved or hashed before every declared path has been shape-checked.
    claim = _safe_claim(tmp_path)
    claim["artifacts"][name] = "0" * 64
    with _no_filesystem(monkeypatch):
        certification = certify_result(claim, tmp_path)
    assert not certification.certified
    assert certification.reason is not None
    assert certification.reason.value == "artifact_unsafe_path"
    assert certification.fresh == {}


@pytest.mark.parametrize("name", UNSAFE_NAMES, ids=UNSAFE_IDS)
def test_nonportable_artifact_name_wins_over_a_malformed_digest(name, tmp_path, monkeypatch):
    claim = _claim("m/algorithm.json", {"m/algorithm.json": "not-a-digest", name: "0" * 64})
    with _no_filesystem(monkeypatch):
        certification = certify_result(claim, tmp_path)
    assert certification.reason is not None
    assert certification.reason.value in {"artifact_unsafe_path", "claim_malformed"}


@pytest.mark.parametrize("name", UNSAFE_NAMES, ids=UNSAFE_IDS)
def test_nonportable_cited_path_never_reaches_the_filesystem(name, tmp_path, monkeypatch):
    # A cited path is checked after the declared artifacts are re-hashed, so
    # the safe artifact may be read; the unsafe name itself never may.
    claim = _safe_claim(tmp_path)
    claim["decomposition_path"] = name
    touched: list[str] = []
    real = {key: getattr(Path, key) for key in ("resolve", "read_bytes", "exists", "is_file", "stat", "open")}

    def recorder(key: str):
        def wrapped(self: Path, *args: object, **kwargs: object) -> object:
            touched.append(str(self))
            return real[key](self, *args, **kwargs)

        return wrapped

    with monkeypatch.context() as patch:
        for key in real:
            patch.setattr(Path, key, recorder(key))
        certification = certify_result(claim, tmp_path)
    assert certification.reason is not None
    assert certification.reason.value == "artifact_unsafe_path"
    allowed = {str(tmp_path), str(tmp_path.resolve())}
    for base in allowed.copy():
        allowed.add(str(Path(base) / "m" / "algorithm.json"))
    assert set(touched) <= allowed, sorted(set(touched) - allowed)


@pytest.mark.parametrize("name", UNSAFE_NAMES, ids=UNSAFE_IDS)
def test_resolve_artifact_rejects_nonportable_names_before_disk(name, tmp_path, monkeypatch):
    with _no_filesystem(monkeypatch):
        assert resolve_artifact(tmp_path, name) is None


@pytest.mark.parametrize("name", SAFE_NAMES, ids=SAFE_IDS)
def test_safe_names_preserve_original_identity(name, tmp_path):
    assert safe_relative_path(name) == Path(name)
    raw = _strassen_bytes()
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    claim = _claim(name, {name: hashlib.sha256(raw).hexdigest()})
    certification = certify_result(claim, tmp_path)
    assert certification.certified, certification.detail
    assert resolve_artifact(tmp_path, name) == target.resolve()


@pytest.mark.parametrize("missing_api", ["legacy", "modern", "both"])
def test_path_policy_does_not_depend_on_version_specific_reserved_api(missing_api, monkeypatch, tmp_path):
    if missing_api in {"legacy", "both"}:
        for cls in PureWindowsPath.__mro__:
            if "is_reserved" in cls.__dict__:
                monkeypatch.delattr(cls, "is_reserved")
        assert not hasattr(PureWindowsPath, "is_reserved")
    if missing_api in {"modern", "both"}:
        monkeypatch.delattr(ntpath, "isreserved", raising=False)
        assert not hasattr(ntpath, "isreserved")

    for name in UNSAFE_NAMES:
        assert safe_relative_path(name) is None
    test_safe_names_preserve_original_identity("nested/artifact.json", tmp_path)

    # Other users of the shared helper keep accepting ordinary names and
    # rejecting devices without either version-specific API.
    check = benchmark_hardening.safe_relative_path
    assert check("nested/artifact.json") == Path("nested/artifact.json")
    assert check("nested/NUL.txt") is None


@pytest.mark.parametrize("name", OTHER_VALID, ids=[f"valid{i}" for i in range(len(OTHER_VALID))])
def test_does_not_ban_other_valid_characters(name):
    assert safe_relative_path(name) == Path(name)


def test_strassen_bundle_is_present():
    # Guard the fixture the matrix depends on, so a moved bundle fails loudly.
    assert (fx.STRASSEN_BUNDLE_DIR / "algorithm.json").is_file()
