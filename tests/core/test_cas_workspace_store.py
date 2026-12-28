from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os

import pytest

from libreevolve.core import cas_store
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.cas_store import CASWorkspaceStore


requires_cas_filesystem = pytest.mark.skipif(
    not (
        all(hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
        and {os.open, os.mkdir, os.link, os.unlink} <= os.supports_dir_fd
    ),
    reason="CAS requires no-follow and descriptor-relative filesystem operations",
)


def test_unsupported_directory_descriptors(tmp_path, monkeypatch):
    # Exercise the native Windows error path on POSIX as well.
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    store = CASWorkspaceStore(tmp_path / "run")
    with pytest.raises(NotImplementedError, match="directory descriptors"):
        store.save(CandidateWorkspace.from_code("hello"))
    with pytest.raises(NotImplementedError, match="directory descriptors"):
        store.load("0" * 64)
    assert not store.run_dir.exists()


@requires_cas_filesystem
def test_round_trip_and_legacy_workspace(tmp_path):
    workspace = CandidateWorkspace(
        {"src/é.py": "print('雪')\r\n", "copy.txt": "print('雪')\r\n", "asset.bin": b"\x00\xff"},
        primary_file="src/é.py",
    )
    # Existing JSON records and direct materialization remain usable.
    legacy = CandidateWorkspace.from_dict(json.loads(json.dumps(workspace.to_dict())))
    legacy.materialize(tmp_path / "legacy")
    store = CASWorkspaceStore(tmp_path / "run")
    key = store.save(legacy)
    restored = store.load(key)
    assert restored.to_dict() == workspace.to_dict()
    restored.materialize(tmp_path / "restored")
    assert (tmp_path / "restored/asset.bin").read_bytes() == b"\x00\xff"
    assert len(list((tmp_path / "run/objects").iterdir())) == 2


def test_reject_external_static_without_writes(tmp_path):
    record = {"path": "asset", "kind": "static", "sha256": "0" * 64, "bytes": 0}
    workspace = CandidateWorkspace({"main.py": "x"}, static_files=(record,))
    store = CASWorkspaceStore(tmp_path / "run")
    with pytest.raises(ValueError, match="embedded"):
        store.save(workspace)
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("key", ["../escape", "A" * 64, "f" * 63, "f" * 65, "", 5])
def test_invalid_keys(tmp_path, key):
    with pytest.raises(ValueError):
        CASWorkspaceStore(tmp_path).load(key)


@requires_cas_filesystem
def test_corrupt_and_missing_objects_and_index(tmp_path):
    store = CASWorkspaceStore(tmp_path)
    workspace = CandidateWorkspace.from_code("value")
    key = store.save(workspace)
    obj = tmp_path / "objects" / hashlib.sha256(b"value").hexdigest()
    obj.write_bytes(b"wrong")
    with pytest.raises(ValueError):
        store.load(key)
    with pytest.raises(ValueError):
        store.save(workspace)
    obj.unlink()
    with pytest.raises(FileNotFoundError):
        store.load(key)
    index = tmp_path / "indexes" / key
    index.write_bytes(b"{}")
    with pytest.raises(ValueError):
        store.load(key)


@requires_cas_filesystem
def test_concurrent_saves(tmp_path):
    store = CASWorkspaceStore(tmp_path)
    workspace = CandidateWorkspace({"main.py": "abc", "x": b"\x00\xff"})
    with ThreadPoolExecutor(max_workers=8) as pool:
        keys = list(pool.map(lambda _: store.save(workspace), range(30)))
    assert len(set(keys)) == 1
    assert store.load(keys[0]).to_dict() == workspace.to_dict()
    assert len(list((tmp_path / "objects").iterdir())) == 2


@requires_cas_filesystem
def test_storage_reduction_for_hundred_snapshots(tmp_path):
    store = CASWorkspaceStore(tmp_path)
    original = 0
    keys = []
    for i in range(100):
        workspace = CandidateWorkspace({
            "main.py": "shared text\n" * 10 + f"# {i}\n",
            "lib.py": "helper text\n" * 3000,
            "asset.bin": b"data\x00" * 6000,
        })
        original += sum(len(x.encode()) for x in workspace.files.values())
        original += sum(int(x["bytes"]) for x in workspace.static_files)
        keys.append(store.save(workspace))
    stored = sum(p.stat().st_size for d in ("objects", "indexes") for p in (tmp_path / d).iterdir())
    assert stored * 10 < original
    assert all(store.load(key).code.endswith(f"# {i}\n") for i, key in enumerate(keys))


@requires_cas_filesystem
def test_index_entries_are_validated_even_when_index_digest_matches(tmp_path):
    store = CASWorkspaceStore(tmp_path)
    key = store.save(CandidateWorkspace.from_code("hello"))
    index = json.loads((tmp_path / "indexes" / key).read_bytes())

    def put_index(value):
        data = json.dumps(value).encode()
        digest = hashlib.sha256(data).hexdigest()
        (tmp_path / "indexes" / digest).write_bytes(data)
        return digest

    index["files"]["main.py"]["bytes"] = 9
    with pytest.raises(ValueError):
        store.load(put_index(index))
    index["files"]["main.py"]["bytes"] = 5
    index["files"]["../bad"] = index["files"].pop("main.py")
    index["primary_file"] = "../bad"
    with pytest.raises(ValueError):
        store.load(put_index(index))
    index["schema"] = "future"
    with pytest.raises(ValueError):
        store.load(put_index(index))


@requires_cas_filesystem
def test_failed_atomic_creation_cleans_temporary_file(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path)

    def fail_link(*args, **kwargs):
        raise OSError("injected failure")

    monkeypatch.setattr("libreevolve.core.cas_store.os.link", fail_link)
    with pytest.raises(OSError, match="injected"):
        store.save(CandidateWorkspace.from_code("hello"))
    assert not list((tmp_path / "objects").iterdir())
    assert not (tmp_path / "indexes").exists()


def _write_index(root, index):
    data = json.dumps(index).encode()
    key = hashlib.sha256(data).hexdigest()
    (root / "indexes" / key).write_bytes(data)
    return key


@requires_cas_filesystem
@pytest.mark.parametrize("count,size", [(256, 1), (1, 2_000_001), (6, 2_000_000)])
def test_oversized_static_manifest_rejected_before_object_reads(tmp_path, monkeypatch, count, size):
    store = CASWorkspaceStore(tmp_path)
    key = store.save(CandidateWorkspace.from_code("hello"))
    index = json.loads((tmp_path / "indexes" / key).read_bytes())
    index["static_files"] = [
        {"path": f"asset-{i}", "kind": "static", "sha256": "0" * 64, "bytes": size}
        for i in range(count)
    ]
    key = _write_index(tmp_path, index)
    original_read = store._read

    def read_index_only(directory, *args):
        assert directory == "indexes", "objects must not be read"
        return original_read(directory, *args)

    monkeypatch.setattr(store, "_read", read_index_only)
    with pytest.raises(ValueError):
        store.load(key)


@requires_cas_filesystem
def test_text_limits_checked_while_loading(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path)
    key = store.save(CandidateWorkspace.from_code("hello"))
    index = json.loads((tmp_path / "indexes" / key).read_bytes())
    index["files"] = {f"{i}.py": {"sha256": hashlib.sha256(b"hello").hexdigest(), "bytes": 5} for i in range(3)}
    index["primary_file"] = "0.py"
    monkeypatch.setattr("libreevolve.core.cas_store.DEFAULT_MAX_CANDIDATE_TOTAL_CHARS", 9)
    reads = []
    original_read = store._read

    def track_read(directory, *args):
        if directory == "objects":
            reads.append(args[0])
        return original_read(directory, *args)

    monkeypatch.setattr(store, "_read", track_read)
    with pytest.raises(ValueError, match="character limit"):
        store.load(_write_index(tmp_path, index))
    assert len(reads) == 2


@requires_cas_filesystem
def test_index_limit_counts_encoded_bytes_before_writes(tmp_path, monkeypatch):
    workspace = CandidateWorkspace({"雪.py": "hello"}, primary_file="雪.py")
    store = CASWorkspaceStore(tmp_path / "run")
    key = store.save(workspace)
    size = (store.run_dir / "indexes" / key).stat().st_size
    monkeypatch.setattr(cas_store, "_MAX_INDEX_BYTES", size)
    assert store.save(workspace) == key
    assert store.load(key).to_dict() == workspace.to_dict()

    monkeypatch.setattr(cas_store, "_MAX_INDEX_BYTES", size - 1)
    with pytest.raises(ValueError, match="Corrupt"):
        store.load(key)
    other = CASWorkspaceStore(tmp_path / "other")
    with pytest.raises(ValueError, match="index exceeds"):
        other.save(workspace)
    assert not other.run_dir.exists()


@requires_cas_filesystem
@pytest.mark.parametrize("directory", ["objects", "indexes"])
def test_corrupt_entry_reads_are_bounded(tmp_path, monkeypatch, directory):
    store = CASWorkspaceStore(tmp_path)
    key = store.save(CandidateWorkspace.from_code("hello"))
    if directory == "indexes":
        target = tmp_path / directory / key
        limit = cas_store._MAX_INDEX_BYTES
    else:
        target = tmp_path / directory / hashlib.sha256(b"hello").hexdigest()
        limit = len(b"hello")
    with target.open("r+b") as stream:
        stream.truncate(limit * 2)
    original_open = os.fdopen
    read_sizes = []

    class TrackedFile:
        def __init__(self, stream):
            self.stream = stream
        def __enter__(self):
            self.stream.__enter__()
            return self
        def __exit__(self, *args):
            return self.stream.__exit__(*args)
        def fileno(self):
            return self.stream.fileno()
        def read(self, size=-1):
            read_sizes.append(size)
            return self.stream.read(size)

    def tracked_open(fd, *args, **kwargs):
        stream = original_open(fd, *args, **kwargs)
        return TrackedFile(stream) if os.path.samestat(os.fstat(fd), target.stat()) else stream

    monkeypatch.setattr(os, "fdopen", tracked_open)
    with pytest.raises(ValueError, match="Corrupt"):
        store.load(key)
    assert read_sizes == [limit + 1]


@requires_cas_filesystem
def test_text_file_byte_ceiling_before_object_read(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path)
    key = store.save(CandidateWorkspace.from_code("hello"))
    index = json.loads((tmp_path / "indexes" / key).read_bytes())
    index["files"]["main.py"]["bytes"] = 4_000_001
    key = _write_index(tmp_path, index)
    original_read = store._read

    def read_index_only(directory, *args):
        assert directory == "indexes"
        return original_read(directory, *args)

    monkeypatch.setattr(store, "_read", read_index_only)
    with pytest.raises(ValueError, match="character limit"):
        store.load(key)


@requires_cas_filesystem
def test_decoded_text_limit_and_multibyte_boundary(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path)
    good = store.save(CandidateWorkspace.from_code("😀" * 4))
    bad = store.save(CandidateWorkspace.from_code("hello"))
    monkeypatch.setattr("libreevolve.core.cas_store.DEFAULT_MAX_CANDIDATE_FILE_CHARS", 4)
    assert store.load(good).code == "😀" * 4
    with pytest.raises(ValueError, match="character limit"):
        store.load(bad)


def _symlink(path, target):
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Cannot create symlinks: {exc}")


@requires_cas_filesystem
@pytest.mark.parametrize("directory", ["parent", "run", "run/objects", "run/indexes"])
def test_linked_store_directory_rejects_reads_and_redirected_writes(tmp_path, directory):
    parent = tmp_path / "parent"
    store = CASWorkspaceStore(parent / "run")
    key = store.save(CandidateWorkspace.from_code("hello"))
    folder = parent if directory == "parent" else parent / directory
    outside = tmp_path / "outside"
    folder.rename(outside)
    _symlink(folder, outside)
    before = set(outside.rglob("*"))
    with pytest.raises(ValueError, match="link"):
        store.save(CandidateWorkspace.from_code("new"))
    assert set(outside.rglob("*")) == before
    with pytest.raises(ValueError, match="link"):
        store.load(key)


@requires_cas_filesystem
@pytest.mark.parametrize("directory", ["objects", "indexes"])
@pytest.mark.parametrize("kind", ["matching link", "dangling link", "hard link", "directory"])
def test_reject_unsafe_digest_entries(tmp_path, directory, kind):
    store = CASWorkspaceStore(tmp_path / "run")
    workspace = CandidateWorkspace.from_code("hello")
    key = store.save(workspace)
    digest = key if directory == "indexes" else hashlib.sha256(b"hello").hexdigest()
    entry = store.run_dir / directory / digest
    outside = tmp_path / "outside"
    entry.rename(outside)
    if kind == "directory":
        entry.mkdir()
    elif kind == "hard link":
        entry.hardlink_to(outside)
    else:
        if kind == "dangling link":
            outside.unlink()
        _symlink(entry, outside)
    with pytest.raises(ValueError, match="link|regular"):
        store.load(key)
    with pytest.raises(ValueError, match="link|regular"):
        store.save(workspace)


@requires_cas_filesystem
def test_reject_junction_before_creating_objects(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path / "run")
    store.run_dir.mkdir()
    monkeypatch.setattr(type(tmp_path), "is_junction", lambda path: path == store.run_dir, raising=False)
    with pytest.raises(ValueError, match="link"):
        store.save(CandidateWorkspace.from_code("hello"))
    assert not list(store.run_dir.iterdir())


@requires_cas_filesystem
def test_concurrent_publication_finishes_before_reuse(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path)
    workspace = CandidateWorkspace.from_code("hello")
    key = store.save(workspace)
    index = tmp_path / "indexes" / key
    temporary = index.with_name(".tmp-publisher")
    temporary.hardlink_to(index)

    # Model the publishing writer removing its temporary name during retry.
    monkeypatch.setattr("time.sleep", lambda delay: temporary.unlink())
    assert store.save(workspace) == key
    assert not temporary.exists()


@requires_cas_filesystem
def test_reject_extra_link_created_during_publication(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path / "run")
    link = os.link

    def publish_shared(source, target, **kwargs):
        link(source, target, **kwargs)
        link(source, tmp_path / "outside", src_dir_fd=kwargs["src_dir_fd"])

    monkeypatch.setattr(os, "link", publish_shared)
    with pytest.raises(ValueError, match="link"):
        store.save(CandidateWorkspace.from_code("hello"))
    assert not (store.run_dir / "indexes").exists()
    assert not list((store.run_dir / "objects").glob(".tmp-*"))


@requires_cas_filesystem
@pytest.mark.parametrize("directory", ["objects", "indexes"])
def test_directory_swap_before_temp_creation(tmp_path, monkeypatch, directory):
    store = CASWorkspaceStore(tmp_path / "run")
    folder = store.run_dir / directory
    outside = tmp_path / "outside"
    outside.mkdir()
    original_open = os.open
    moved = tmp_path / "moved"

    def swap_before_create(name, flags, *args, dir_fd=None, **kwargs):
        if flags & os.O_CREAT and folder.exists() and not moved.exists():
            folder.rename(moved)
            _symlink(folder, outside)
        return original_open(name, flags, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(os, "open", swap_before_create)
    with pytest.raises(ValueError, match="link"):
        store.save(CandidateWorkspace.from_code("hello"))
    assert moved.is_dir()
    assert not list(outside.iterdir())
    assert not list(moved.glob(".tmp-*"))


@requires_cas_filesystem
@pytest.mark.parametrize("directory", ["objects", "indexes"])
def test_read_stays_in_open_directory(tmp_path, monkeypatch, directory):
    store = CASWorkspaceStore(tmp_path / "run")
    key = store.save(CandidateWorkspace.from_code("hello"))
    digest = key if directory == "indexes" else hashlib.sha256(b"hello").hexdigest()
    folder = store.run_dir / directory
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / digest).write_bytes(b"wrong")
    original_open = os.open

    def swap_before_read(name, *args, **kwargs):
        if name == digest:
            folder.rename(tmp_path / "moved")
            _symlink(folder, outside)
        return original_open(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_before_read)
    assert store.load(key).code == "hello"
    assert folder.is_symlink()


@requires_cas_filesystem
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFOs")
def test_check_opened_file_type(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path)
    key = store.save(CandidateWorkspace.from_code("hello"))
    original_open = os.open

    def swap_to_fifo(name, *args, **kwargs):
        if name == key:
            entry = tmp_path / "indexes" / key
            entry.unlink()
            os.mkfifo(entry)
            assert args[0] & os.O_NONBLOCK
        return original_open(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_to_fifo)
    with pytest.raises(ValueError, match="regular"):
        store.load(key)


@requires_cas_filesystem
def test_shared_temp_rejected_before_write(tmp_path, monkeypatch):
    store = CASWorkspaceStore(tmp_path / "run")
    outside = tmp_path / "outside"
    original_open = os.open

    def share_temp(name, flags, *args, dir_fd=None, **kwargs):
        fd = original_open(name, flags, *args, dir_fd=dir_fd, **kwargs)
        if flags & os.O_CREAT:
            os.link(name, outside, src_dir_fd=dir_fd)
        return fd

    monkeypatch.setattr(os, "open", share_temp)
    with pytest.raises(ValueError, match="link"):
        store.save(CandidateWorkspace.from_code("hello"))
    assert outside.read_bytes() == b""
    assert not list((store.run_dir / "objects").iterdir())


@requires_cas_filesystem
@pytest.mark.parametrize("directory", ["run", "objects"])
@pytest.mark.parametrize("rotate_after", ["objects", "indexes"])
@pytest.mark.parametrize("replace", [False, True])
def test_directory_rotation_during_save(tmp_path, monkeypatch, directory, rotate_after, replace):
    store = CASWorkspaceStore(tmp_path / "run")
    folder = store.run_dir if directory == "run" else store.run_dir / "objects"
    moved = tmp_path / "moved"
    put = store._put

    def rotate_after_put(*args):
        digest = put(*args)
        if args[-2] == rotate_after:
            folder.rename(moved)
            if replace:
                folder.mkdir()
        return digest

    monkeypatch.setattr(store, "_put", rotate_after_put)
    with pytest.raises(ValueError, match="directory changed"):
        store.save(CandidateWorkspace.from_code("hello"))
    assert moved.is_dir()
    if replace:
        assert not list(folder.iterdir())
    else:
        assert not folder.exists()
    if rotate_after == "objects":
        assert not (store.run_dir / "indexes").exists()
