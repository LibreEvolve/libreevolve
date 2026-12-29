"""Streaming zlib archives for opaque checkpoint bytes.

Keep the returned metadata in a trusted location: a digest detects mismatch,
not provenance. Publication uses a same-directory hard link so an existing
path (including a symlink) is never replaced, even under concurrent writers.
Scratch-file cleanup is best effort and can leave a temporary file for
inspection.
"""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import tempfile
import zlib
from contextlib import contextmanager, suppress
from collections.abc import Iterator
from typing import BinaryIO

_CHUNK = 64 * 1024


@dataclass(frozen=True)
class CheckpointInfo:
    """SHA-256 and byte length of the uncompressed checkpoint."""

    sha256: str
    size: int


@contextmanager
def _publication(destination: Path) -> Iterator[BinaryIO]:
    """Write privately, then publish without replacing any directory entry."""
    fd, name = tempfile.mkstemp(prefix='.checkpoint-', dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            yield output
        os.link(name, destination)
    finally:
        with suppress(OSError):
            os.unlink(name)


def pack_checkpoint(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> CheckpointInfo:
    """Compress a checkpoint and return the digest and length of its bytes."""
    digest = hashlib.sha256()
    size = 0
    compressor = zlib.compressobj(level=9, wbits=zlib.MAX_WBITS)
    with open(source, 'rb') as input_file, _publication(Path(destination)) as output:
        while chunk := input_file.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
            output.write(compressor.compress(chunk))
        output.write(compressor.flush())
    return CheckpointInfo(digest.hexdigest(), size)


def restore_checkpoint(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    info: CheckpointInfo,
    *,
    max_size: int,
) -> None:
    """Restore one complete zlib stream only after its size and digest match.

    ``max_size`` is an independent caller-supplied limit on uncompressed bytes.
    Neither the archive nor its metadata authenticate the checkpoint's origin.
    """
    if type(max_size) is not int or max_size < 0:
        raise ValueError('max_size must be a non-negative integer')
    if type(info.size) is not int or info.size < 0 or info.size > max_size:
        raise ValueError('checkpoint size exceeds limit or is invalid')
    digest = hashlib.sha256()
    size = 0
    decoder = zlib.decompressobj()
    try:
        with open(source, 'rb') as input_file, _publication(Path(destination)) as output:
            while chunk := input_file.read(_CHUNK):
                if decoder.eof:
                    raise ValueError('trailing compressed data')
                while chunk:
                    decoded = decoder.decompress(chunk, min(_CHUNK, max_size - size + 1))
                    size += len(decoded)
                    if size > max_size or size > info.size:
                        raise ValueError('checkpoint size exceeds limit or expected size')
                    digest.update(decoded)
                    output.write(decoded)
                    if decoder.unused_data:
                        raise ValueError('trailing compressed data')
                    chunk = decoder.unconsumed_tail
            if not decoder.eof:
                raise ValueError('incomplete compressed stream')
            if size != info.size or digest.hexdigest() != info.sha256:
                raise ValueError('checkpoint digest or size mismatch')
    except zlib.error as exc:
        raise ValueError('invalid compressed stream') from exc
