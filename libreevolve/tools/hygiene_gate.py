"""Internal, read-only hygiene checks for one repository-relative file.

Callers supply the file bytes and decide which paths to inspect and which
binary files are exempt from the size limit. This module does no I/O.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
import re

from libreevolve.core.redaction import redact_sensitive_text


_MAX_BINARY_BYTES = 1024 * 1024
_ALLOWLIST_PRAGMA = '# pragma: allowlist secret'


@dataclass(frozen=True)
class FileFinding:
    path: str
    reason: str


def file_findings(
    path: str | PurePosixPath, content: bytes, *, binary_exempt: bool = False
) -> list[FileFinding]:
    """Return stable path/reason records without including file contents.

    Text is UTF-8 without NUL bytes; other content is treated as binary.
    Exemptions apply only to the binary size check, not artifact paths.
    """
    relative = PurePosixPath(path)
    name = relative.as_posix()
    findings: list[FileFinding] = []

    def add(reason: str) -> None:
        findings.append(FileFinding(name, reason))

    if 'runs' in relative.parts:
        add('runs_artifact')
    if relative.name.startswith('PROMPT_') and relative.name.endswith('.md'):
        add('prompt_artifact')

    try:
        text = content.decode('utf-8')
    except UnicodeDecodeError:
        text = None
    if text is None or '\0' in text:
        if len(content) > _MAX_BINARY_BYTES and not binary_exempt:
            add('oversized_binary')
        return findings

    # Keep line breaks when masking exempt lines, so multiline redaction rules
    # still apply to the remaining text without joining unrelated lines.
    checked = ''.join(
        '\n' if _ALLOWLIST_PRAGMA in line else line
        for line in re.split(r'(?<=\n)|(?<=\r)(?!\n)', text)
    )
    if redact_sensitive_text(checked) != checked:
        add('literal_secret')
    if b'\r\n' in content and content.count(b'\n') > content.count(b'\r\n'):
        add('mixed_line_endings')
    return findings
