"""Read-only, best-effort privacy audit of a local run directory.

Results contain relative locations and hashes only. An incomplete scan must not
be treated as a clean scan. This scanner does not prove that a run is safe.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from collections.abc import Iterable
from typing import Any

from libreevolve.core.redaction import REDACTION_RULES, redact_sensitive_text

DEFAULT_MAX_FILE_BYTES = 8 * 1024 * 1024
_HOME = re.compile(r"(?i)(?:/home/[^/\s\"'\\]+|/users/[^/\s\"'\\]+|[a-z]:\\users\\[^\\/\s\"']+)(?:[/\\][^\s\"']*)?")
_JSON_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"')
_HAS_SAFE_OPEN = hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
_SAFE_COMPONENT = re.compile(r"[A-Za-z0-9._-]+\Z")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8', errors='surrogatepass')).hexdigest()


def _matches(text: str, labels: tuple[str, ...]) -> list[tuple[int, str, str]]:
    matches = []
    if redact_sensitive_text(text) != text:
        for rule in REDACTION_RULES:
            for match in rule.pattern.finditer(text):
                if rule.pattern.sub(rule.replacement, match.group()) != match.group():
                    matches.append((match.start(), 'secret', match.group()))
    for match in _HOME.finditer(text):
        matches.append((match.start(), 'home_path', match.group()))
    for label in labels:
        start = 0
        while (index := text.find(label, start)) != -1:
            matches.append((index, 'held_out_label', label))
            start = index + len(label)
    return matches


def _safe_path(parts: tuple[str, ...], labels: tuple[str, ...]) -> str:
    safe = []
    for part in parts:
        if not _SAFE_COMPONENT.fullmatch(part) or _matches(part, labels):
            safe.append('[name-' + _digest(part)[:16] + ']')
        else:
            safe.append(part)
    path = '/'.join(safe) or '.'
    # A sequence of individually harmless names can form a home path.
    if _matches('/' + path, labels):
        return '[path-' + _digest('/'.join(parts))[:16] + ']'
    return path


def scan_run(run_dir: str | os.PathLike[str], *, holdout_labels: Iterable[str] = (),
             max_file_bytes: int = DEFAULT_MAX_FILE_BYTES) -> dict[str, Any]:
    """Scan every regular file beneath *run_dir* without following symlinks.

    ``complete`` is false for inaccessible, linked, special, invalid UTF-8,
    changed or oversized entries. Labels are literal, case-sensitive strings.
    Findings use one-based lines (zero for a filename), and SHA-256 of each
    detected excerpt. The output contains no content or absolute paths.
    """
    if isinstance(holdout_labels, (str, bytes)):
        raise ValueError('invalid holdout labels')
    try:
        labels = tuple(holdout_labels)
    except TypeError:
        raise ValueError('invalid holdout labels') from None
    if any(not isinstance(label, str) or not label for label in labels):
        raise ValueError('invalid holdout labels')
    if not isinstance(max_file_bytes, int) or isinstance(max_file_bytes, bool) or max_file_bytes < 0:
        raise ValueError('invalid byte limit')
    labels = tuple(sorted(set(labels)))
    result: dict[str, Any] = {'complete': True, 'files_scanned': 0, 'findings': [], 'errors': []}
    findings: set[tuple[str, int, str, str]] = set()

    def error(parts: tuple[str, ...], reason: str) -> None:
        result['complete'] = False
        result['errors'].append({'file': _safe_path(parts, labels), 'reason': reason})

    def inspect_text(text: str, parts: tuple[str, ...], line: int | None = None) -> None:
        path = _safe_path(parts, labels)
        for index, category, excerpt in _matches(text, labels):
            number = line if line is not None else text.count('\n', 0, index) + 1
            findings.add((path, number, category, _digest(excerpt)))

    # Descriptor-relative, no-follow opens keep replaced directory entries from
    # redirecting traversal outside the root. Fail closed where unavailable.
    if not _HAS_SAFE_OPEN:
        error((), 'unsupported_platform')
        return result
    nofollow = os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0)
    directory_flags = os.O_RDONLY | nofollow | os.O_DIRECTORY

    def walk(fd: int, parts: tuple[str, ...]) -> None:
        try:
            before_dir = os.fstat(fd)
            names = sorted(os.listdir(fd))
        except OSError:
            error(parts, 'unreadable')
            return
        for name in names:
            child = parts + (name,)
            inspect_text(name, child, 0)
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    error(child, 'symlink')
                    continue
                if stat.S_ISDIR(info.st_mode):
                    child_fd = os.open(name, directory_flags, dir_fd=fd)
                    try:
                        opened_dir = os.fstat(child_fd)
                        if (opened_dir.st_dev, opened_dir.st_ino) != (info.st_dev, info.st_ino):
                            error(child, 'changed')
                            continue
                        walk(child_fd, child)
                    finally:
                        os.close(child_fd)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    error(child, 'unsupported_file')
                    continue
                file_fd = os.open(name, os.O_RDONLY | nofollow, dir_fd=fd)
                try:
                    opened = os.fstat(file_fd)
                    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        error(child, 'changed')
                        continue
                    if opened.st_size > max_file_bytes:
                        error(child, 'oversized')
                        continue
                    with os.fdopen(file_fd, 'rb', closefd=False) as stream:
                        data = stream.read(max_file_bytes + 1)
                    after = os.fstat(file_fd)
                    if len(data) > max_file_bytes:
                        error(child, 'oversized')
                        continue
                    if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                        error(child, 'changed')
                        continue
                    try:
                        text = data.decode('utf-8')
                    except UnicodeDecodeError:
                        error(child, 'invalid_utf8')
                        continue
                    result['files_scanned'] += 1
                    inspect_text(text, child)
                    # Decode JSON string literals independently so JSONL and
                    # malformed surrounding documents still reveal escapes.
                    for match in _JSON_STRING.finditer(text):
                        try:
                            decoded = json.loads(match.group())
                        except (ValueError, UnicodeError):
                            continue
                        if decoded != match.group()[1:-1]:
                            inspect_text(decoded, child, text.count('\n', 0, match.start()) + 1)
                finally:
                    os.close(file_fd)
            except OSError:
                error(child, 'unreadable')
        try:
            after_names = sorted(os.listdir(fd))
            after_dir = os.fstat(fd)
            if names != after_names or (before_dir.st_mtime_ns, before_dir.st_ctime_ns) != (after_dir.st_mtime_ns, after_dir.st_ctime_ns):
                error(parts, 'changed')
        except OSError:
            error(parts, 'unreadable')

    try:
        root_fd = os.open(Path(run_dir), directory_flags)
    except (OSError, ValueError):
        error((), 'unreadable')
        return result
    try:
        walk(root_fd, ())
    finally:
        os.close(root_fd)
    result['findings'] = [dict(file=path, line=line, category=category, sha256_excerpt=digest)
                          for path, line, category, digest in sorted(findings)]
    result['errors'].sort(key=lambda item: (item['file'], item['reason']))
    return result
