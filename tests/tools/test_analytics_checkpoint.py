import hashlib
import os
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from libreevolve.tools.analytics_checkpoint import pack_checkpoint, restore_checkpoint


def _deny_staging_unlink(tmp_path, monkeypatch):
    unlink = os.unlink

    def unlink_with_failure(path, *, dir_fd=None):
        candidate = Path(os.fsdecode(path))
        if candidate.parent == tmp_path and candidate.name.startswith('.checkpoint-'):
            raise PermissionError('staging cleanup denied')
        return unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, 'unlink', unlink_with_failure)


def test_round_trip_and_determinism(tmp_path):
    data = random.Random(123).randbytes(800000) + b'\x00\xff'
    source = tmp_path / 'source'
    source.write_bytes(data)
    first = tmp_path / 'first.z'
    info = pack_checkpoint(source, first)
    os.utime(source, (1, 1))
    other = tmp_path / 'other'
    other.write_bytes(data)
    second = tmp_path / 'second.z'
    assert pack_checkpoint(other, second) == info
    assert first.read_bytes() == second.read_bytes()
    assert info.sha256 == hashlib.sha256(data).hexdigest()
    assert info.size == len(data)
    target = tmp_path / 'restored'
    restore_checkpoint(first, target, info, max_size=len(data))
    assert target.read_bytes() == source.read_bytes() == data


def test_empty_round_trip(tmp_path):
    source = tmp_path / 'empty'
    source.write_bytes(b'')
    archive = tmp_path / 'archive'
    info = pack_checkpoint(source, archive)
    dest = tmp_path / 'dest'
    restore_checkpoint(archive, dest, info, max_size=0)
    assert dest.read_bytes() == b''


@pytest.mark.parametrize('kind', ['digest', 'size', 'truncated', 'corrupt', 'trailing', 'overflow'])
def test_bad_archive_leaves_no_result(tmp_path, kind):
    source = tmp_path / 'source'
    source.write_bytes(b'abc' * 100000)
    archive = tmp_path / 'archive'
    info = pack_checkpoint(source, archive)
    original = archive.read_bytes()
    limit = info.size
    if kind == 'digest':
        info = replace(info, sha256='0' * 64)
    elif kind == 'size':
        info = replace(info, size=info.size - 1)
    elif kind == 'truncated':
        archive.write_bytes(original[:-1])
    elif kind == 'corrupt':
        damaged = bytearray(original)
        damaged[len(damaged) // 2] ^= 0x80
        archive.write_bytes(damaged)
    elif kind == 'trailing':
        archive.write_bytes(original + original)
    else:
        limit -= 1
    before = set(tmp_path.iterdir())
    with pytest.raises(ValueError):
        restore_checkpoint(archive, tmp_path / 'dest', info, max_size=limit)
    assert set(tmp_path.iterdir()) == before
    assert source.read_bytes() == b'abc' * 100000


def test_collisions_and_same_path_preserve_inputs(tmp_path):
    source = tmp_path / 'source'
    source.write_bytes(b'data')
    archive = tmp_path / 'archive'
    info = pack_checkpoint(source, archive)
    compressed = archive.read_bytes()
    actions = [
        lambda: pack_checkpoint(source, archive),
        lambda: pack_checkpoint(source, source),
        lambda: restore_checkpoint(archive, source, info, max_size=4),
        lambda: restore_checkpoint(archive, archive, info, max_size=4),
    ]
    for action in actions:
        with pytest.raises(FileExistsError):
            action()
    assert source.read_bytes() == b'data'
    assert archive.read_bytes() == compressed
    assert {p.name for p in tmp_path.iterdir()} == {'source', 'archive'}


def test_concurrent_publish_has_one_winner(tmp_path):
    source = tmp_path / 'source'
    source.write_bytes(b'concurrent' * 10000)
    dest = tmp_path / 'archive'

    def publish():
        try:
            return pack_checkpoint(source, dest)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: publish(), range(2)))
    assert sum(item is not None for item in results) == 1
    result = next(item for item in results if item is not None)
    restore_checkpoint(dest, tmp_path / 'restored', result, max_size=source.stat().st_size)
    assert (tmp_path / 'restored').read_bytes() == source.read_bytes()
    assert {p.name for p in tmp_path.iterdir()} == {'source', 'archive', 'restored'}


def test_publication_failure_removes_temporary_file(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.write_bytes(b'data')

    def fail(*args, **kwargs):
        raise OSError('publication failed')

    monkeypatch.setattr(os, 'link', fail)
    with pytest.raises(OSError, match='publication failed'):
        pack_checkpoint(source, tmp_path / 'archive')
    assert list(tmp_path.iterdir()) == [source]


def test_pack_returns_restorable_metadata_when_staging_cleanup_fails(tmp_path, monkeypatch):
    data = b'checkpoint data'
    source = tmp_path / 'source'
    source.write_bytes(data)
    archive = tmp_path / 'archive'
    with monkeypatch.context() as patch:
        _deny_staging_unlink(tmp_path, patch)
        info = pack_checkpoint(source, archive)

    assert info.size == len(data)
    assert info.sha256 == hashlib.sha256(data).hexdigest()
    (staging,) = tmp_path.glob('.checkpoint-*')
    assert staging.samefile(archive)
    destination = tmp_path / 'restored'
    restore_checkpoint(archive, destination, info, max_size=len(data))
    assert destination.read_bytes() == data


def test_restore_returns_after_publication_when_staging_cleanup_fails(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.write_bytes(b'data')
    archive = tmp_path / 'archive'
    info = pack_checkpoint(source, archive)
    destination = tmp_path / 'restored'
    _deny_staging_unlink(tmp_path, monkeypatch)

    assert restore_checkpoint(archive, destination, info, max_size=info.size) is None
    assert destination.read_bytes() == b'data'
    (staging,) = tmp_path.glob('.checkpoint-*')
    assert staging.samefile(destination)


def test_restore_preserves_validation_error_when_staging_cleanup_fails(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.write_bytes(b'data')
    archive = tmp_path / 'archive'
    info = replace(pack_checkpoint(source, archive), sha256='0' * 64)
    destination = tmp_path / 'restored'
    _deny_staging_unlink(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match='checkpoint digest or size mismatch'):
        restore_checkpoint(archive, destination, info, max_size=info.size)

    assert not destination.exists()
    (staging,) = tmp_path.glob('.checkpoint-*')
    assert staging.read_bytes() == b'data'


def test_restore_preserves_publication_error_when_staging_cleanup_fails(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.write_bytes(b'data')
    archive = tmp_path / 'archive'
    info = pack_checkpoint(source, archive)
    destination = tmp_path / 'restored'
    publication_error = OSError('publication failed')

    def fail_link(*args, **kwargs):
        raise publication_error

    monkeypatch.setattr(os, 'link', fail_link)
    _deny_staging_unlink(tmp_path, monkeypatch)
    with pytest.raises(OSError) as error:
        restore_checkpoint(archive, destination, info, max_size=info.size)

    assert error.value is publication_error
    assert not destination.exists()


def test_restore_preserves_collision_when_staging_cleanup_fails(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.write_bytes(b'data')
    archive = tmp_path / 'archive'
    info = pack_checkpoint(source, archive)
    destination = tmp_path / 'restored'
    destination.write_bytes(b'existing')
    _deny_staging_unlink(tmp_path, monkeypatch)

    with pytest.raises(FileExistsError):
        restore_checkpoint(archive, destination, info, max_size=info.size)

    assert destination.read_bytes() == b'existing'
