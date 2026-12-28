import os
import pytest

from libreevolve.problems.benchmarks import matrix_artifact_identity as identity
from libreevolve.problems.benchmarks.matrix_artifact_identity import (
    InventoryError,
    inventory_artifacts,
    recheck_inventory,
)


@pytest.mark.parametrize("name", ["a/" * 10000 + "a", "a" * 4097, "a/" * 64 + "a"])
def test_oversized_names_rejected_before_path_parsing(tmp_path, monkeypatch, name):
    def forbidden(_name):
        pytest.fail("oversized name reached path parsing")

    monkeypatch.setattr(identity, "safe_relative_path", forbidden)
    with pytest.raises(InventoryError, match="invalid relative name"):
        inventory_artifacts(tmp_path, [name], max_files=1, max_bytes=0)
    record = {
        "schema": identity.SCHEMA,
        "files": [{"path": name, "size_bytes": 0, "sha256": "0" * 64}],
        "sha256": "0" * 64,
    }
    assert not recheck_inventory(tmp_path, record, max_files=1, max_bytes=0)


def test_name_bounds_include_limit():
    assert identity._names(["a/" * 63 + "a"], 1) == ["a/" * 63 + "a"]
    name = "/".join(["a" * 64] * 63 + ["b" * 64])
    assert len(name) == 4159
    name = name[:4096]
    assert identity._names([name], 1) == [name]


needs_safe_open = pytest.mark.skipif(
    not all(hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
    or os.open not in os.supports_dir_fd,
    reason="descriptor-relative no-follow access unavailable",
)


def populate(root):
    (root / "nested").mkdir()
    (root / "nested" / "a.json").write_bytes(b"hello")
    (root / "b.txt").write_bytes(b"world!")


@needs_safe_open
@pytest.mark.parametrize("shared", [True, False], ids=["shared", "separate"])
def test_deep_selection_under_descriptor_limit(tmp_path, shared):
    resource = pytest.importorskip("resource")
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    soft, hard = limits
    if soft != resource.RLIM_INFINITY and soft < 256:
        pytest.skip("insufficient descriptors for the default file count")
    names = []
    for index in range(128):
        parent = tmp_path / ("shared" if shared else str(index)) / "a/b/c/d/e/f"
        parent.mkdir(parents=True, exist_ok=True)
        member = parent / str(index)
        member.touch()
        names.append(member.relative_to(tmp_path).as_posix())

    try:
        if soft == resource.RLIM_INFINITY or soft > 1024:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1024, hard))
        record = inventory_artifacts(tmp_path, names)
        assert len(record["files"]) == len(names)
        assert recheck_inventory(tmp_path, record)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)


@needs_safe_open
def test_uncached_directory_change_during_read(tmp_path, monkeypatch):
    first = "a/" * 63 + "empty"
    (tmp_path / first).parent.mkdir(parents=True)
    (tmp_path / first).touch()
    parent = tmp_path / "z"
    parent.mkdir()
    (parent / "data").write_bytes(b"last")
    record = inventory_artifacts(tmp_path, [first, "z/data"])
    before = parent.stat().st_ctime_ns
    read = os.read

    def change_directory(fd, size):
        chunk = read(fd, size)
        if chunk == b"last":
            (parent / "other").touch()
        return chunk

    monkeypatch.setattr(os, "read", change_directory)
    valid = recheck_inventory(tmp_path, record)
    assert (parent / "other").exists()
    if parent.stat().st_ctime_ns == before:
        pytest.skip("directory change time did not advance")
    assert not valid


@needs_safe_open
def test_deterministic_and_rechecks(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    populate(a)
    populate(b)
    first = inventory_artifacts(a, ["b.txt", "nested/a.json"])
    second = inventory_artifacts(b, ["nested/a.json", "b.txt"])
    assert first == second
    assert [r["path"] for r in first["files"]] == ["b.txt", "nested/a.json"]
    assert [r["size_bytes"] for r in first["files"]] == [6, 5]
    assert recheck_inventory(b, first)
    (b / "b.txt").write_bytes(b"WORLD!")
    assert not recheck_inventory(b, first)
    (b / "b.txt").unlink()
    assert not recheck_inventory(b, first)


@pytest.mark.parametrize("name", ["../secret", "/absolute", "C:/x", "NUL.txt", "x.", "x:stream", "a\\b", "a/./b"])
def test_invalid_names_refused_without_path_leak(tmp_path, name):
    with pytest.raises(InventoryError) as exc:
        inventory_artifacts(tmp_path, [name])
    assert str(tmp_path) not in str(exc.value)
    assert name not in str(exc.value)


@pytest.mark.parametrize("names", [["a", "a"], ["A", "a"], ["Dir/a", "dir/b"], ["é", "e\u0301"], ["a", "a/b"], ["a/b", "a"]])
def test_conflicting_portable_names(tmp_path, names):
    with pytest.raises(InventoryError):
        inventory_artifacts(tmp_path, names)


@needs_safe_open
def test_limits_before_reading(tmp_path, monkeypatch):
    populate(tmp_path)
    def forbidden(*args):
        pytest.fail("file contents read before bounds checked")
    monkeypatch.setattr(os, "read", forbidden)
    with pytest.raises(InventoryError):
        inventory_artifacts(tmp_path, ["b.txt", "nested/a.json"], max_files=1)
    with pytest.raises(InventoryError):
        inventory_artifacts(tmp_path, ["b.txt", "nested/a.json"], max_bytes=10)


@needs_safe_open
def test_links_and_nonfiles_refused(tmp_path):
    populate(tmp_path)
    try:
        (tmp_path / "link").symlink_to(tmp_path / "b.txt")
        (tmp_path / "dirlink").symlink_to(tmp_path / "nested", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    for name in ("link", "dirlink/a.json", "nested"):
        with pytest.raises(InventoryError):
            inventory_artifacts(tmp_path, [name])


@needs_safe_open
def test_untrusted_records(tmp_path):
    populate(tmp_path)
    record = inventory_artifacts(tmp_path, ["b.txt"])
    record["files"][0]["sha256"] = "0" * 64
    assert not recheck_inventory(tmp_path, record)
    for invalid in ({}, {"files": [{"path": "../secret"}]}, {"files": []}):
        assert not recheck_inventory(tmp_path, invalid)


@needs_safe_open
def test_growth_during_read_is_refused(tmp_path, monkeypatch):
    (tmp_path / "data").write_bytes(b"abc")
    read = os.read
    def grow(fd, size):
        with (tmp_path / "data").open("ab") as handle:
            handle.write(b"extra")
        return read(fd, size)
    monkeypatch.setattr(os, "read", grow)
    with pytest.raises(InventoryError):
        inventory_artifacts(tmp_path, ["data"])


@needs_safe_open
def test_read_failure_is_sanitized(tmp_path, monkeypatch):
    (tmp_path / "data").write_bytes(b"abc")
    def fail(fd, size):
        raise OSError(str(tmp_path))
    monkeypatch.setattr(os, "read", fail)
    with pytest.raises(InventoryError) as exc:
        inventory_artifacts(tmp_path, ["data"])
    assert str(tmp_path) not in str(exc.value)


def test_safe_access_unavailable_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "supports_dir_fd", set())
    with pytest.raises(InventoryError, match="safe file access unavailable"):
        inventory_artifacts(tmp_path, [])


@needs_safe_open
def test_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_bytes(b"outside")
    try:
        (root / "escape").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(InventoryError):
        inventory_artifacts(root, ["escape/data"])


@needs_safe_open
@pytest.mark.parametrize("replacement", ["symlink", "directory", "file", "growth"])
def test_recheck_refuses_changes_while_reading_later_member(tmp_path, monkeypatch, replacement):
    parent = tmp_path / "a"
    parent.mkdir()
    populate(parent)
    member = parent / "nested" / "a.json"
    later = tmp_path / "z"
    later.write_bytes(b"last")
    record = inventory_artifacts(tmp_path, ["a/nested/a.json", "z"])
    read = os.read

    def swap_during_read(fd, size):
        chunk = read(fd, size)
        if chunk == b"last":
            old = tmp_path / "old"
            if replacement == "symlink":
                parent.rename(old)
                parent.symlink_to(old, target_is_directory=True)
            elif replacement == "directory":
                # Only the outer directory changes identity.
                parent.rename(old)
                parent.mkdir()
                (old / "nested").rename(parent / "nested")
            elif replacement == "file":
                member.rename(old)
                member.write_bytes(b"hello")
            else:
                member.write_bytes(b"changed")
        return chunk

    monkeypatch.setattr(os, "read", swap_during_read)
    assert not recheck_inventory(tmp_path, record)


@needs_safe_open
def test_inventory_refuses_parent_swap_during_read(tmp_path, monkeypatch):
    populate(tmp_path)
    read = os.read

    def replace_parent(fd, size):
        chunk = read(fd, size)
        if chunk:
            (tmp_path / "nested").rename(tmp_path / "old")
            (tmp_path / "nested").mkdir()
            (tmp_path / "nested" / "a.json").write_bytes(b"other")
        return chunk

    monkeypatch.setattr(os, "read", replace_parent)
    with pytest.raises(InventoryError):
        inventory_artifacts(tmp_path, ["nested/a.json"])


@needs_safe_open
@pytest.mark.parametrize("suffix", ["", "/", "/.", "//./", "/nested", "/nested/.."])
@pytest.mark.parametrize("recheck", [False, True])
def test_root_links_refused(tmp_path, suffix, recheck):
    real = tmp_path / "real"
    real.mkdir()
    (real / "nested").mkdir()
    (real / "data").write_bytes(b"same")
    (real / "nested" / "data").write_bytes(b"same")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    root = str(alias) + suffix
    if recheck:
        record = inventory_artifacts(real, ["data"])
        assert not recheck_inventory(root, record)
    else:
        with pytest.raises(InventoryError):
            inventory_artifacts(root, ["data"])


@needs_safe_open
def test_root_spellings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    populate(tmp_path)
    record = inventory_artifacts(tmp_path, ["b.txt"])
    for root in (".", "./", "nested/..", f"{tmp_path}//./"):
        assert recheck_inventory(root, record)
    assert recheck_inventory("nested/.", inventory_artifacts(tmp_path / "nested", ["a.json"]))
    assert recheck_inventory("/", inventory_artifacts("/", []))
    assert not recheck_inventory("", record)
