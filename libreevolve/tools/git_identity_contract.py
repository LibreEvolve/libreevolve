"""Validate a bounded Git identity response supplied by a capture adapter.

The caller owns subprocess execution and must mark any incomplete capture as such.
This parser never treats a prefix of output as a complete identity.
"""
from __future__ import annotations

import re


class IncompleteGitIdentity(ValueError):
    """The response cannot establish a complete Git identity."""


def parse_git_identity(stdout: bytes, *, complete: bool, max_bytes: int = 128) -> str:
    """Return a full SHA-1 or SHA-256 object ID from a complete Git response.

    ``complete`` must only be true when the capturing adapter observed EOF without
    dropping bytes. This function does not run Git or bound subprocess output.
    """
    if not isinstance(stdout, bytes):
        raise TypeError("stdout must be bytes")
    if type(complete) is not bool:
        raise TypeError("complete must be a bool")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    if not complete or len(stdout) > max_bytes:
        raise IncompleteGitIdentity("Git identity output is incomplete or oversized")
    if not re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n?", stdout):
        raise IncompleteGitIdentity("Git identity output is invalid")
    return stdout.rstrip(b"\n").decode("ascii")
