"""Problem-local context ingestion for ``<problem>/context/``.

``load_context_files`` reads human-written reference text (notes, papers as
plain text, helper code) that a problem ships next to its task description and
returns it as prompt-ready excerpts plus JSON-safe provenance.  It fails closed:

* the context directory and every entry inside it must be a regular file or
  directory, never a symlink or Windows junction, so nothing outside the
  problem directory can be read through it;
* manifest patterns are problem-relative globs that cannot climb out of the
  context directory;
* binary, non-UTF-8 and oversized sources, entry/depth bombs and total-size
  overruns raise :class:`ContextLoadError` with a typed
  :class:`ContextLoadFailure` code (or, for per-source failures under
  ``on_source_failure: skip``, become bounded diagnostics);
* secret-like text in a source is redacted with the shared redaction grammar
  before any excerpt is cut, and secret-like source *paths* are rejected;
* a source that is a byte copy of held-out evidence is rejected, so held-out
  data never reaches a prompt through context.

A problem without a ``context/`` directory yields ``({}, [], {})``, which keeps
problems that predate context ingestion byte-identical.

The default excerpt is the head of each source. A manifest may opt in to
``excerpt_policy: bm25_chunks``: each over-long source is then split into
overlapping, cited chunks ranked against the task description (see
:mod:`libreevolve.problems.context_retrieval`), and ``.pdf`` sources are
accepted through the optional ``pypdf`` extra. Size bounds, redaction and the
held-out copy check apply unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
import fnmatch
import hashlib
import importlib.util
import os
from pathlib import Path, PurePosixPath
import re
import unicodedata

import yaml

from libreevolve.core.evidence_partition import HeldOutPartition
from libreevolve.core.path_utils import is_path_link, is_windows_reserved_name
from libreevolve.core.redaction import (
    REDACTION_GRAMMAR_VERSION,
    redact_sensitive_text,
)
from libreevolve.core.yaml_utils import redacted_yaml_error, safe_load_unique
from libreevolve.problems.context_retrieval import (
    PDF_PAGE_SEPARATOR,
    ContextRetrievalError,
    document_from_text,
    extract_pdf_pages,
    ranked_excerpt,
)

CONTEXT_POLICY_SCHEMA = "libreevolve.problem_context_policy.v1"
CONTEXT_DIRNAME = "context"
CONTEXT_MANIFEST_NAMES = ("context.yaml", "context.yml")
CONTEXT_TEXT_EXTENSIONS = (".md", ".py", ".txt")
CONTEXT_PDF_EXTENSION = ".pdf"
CONTEXT_EXCERPT_POLICIES = ("head", "bm25_chunks")
CONTEXT_SOURCE_ROLES = frozenset({
    "human_instructions", "equations", "code_snippets", "literature_pdfs",
    "background_references",
})

# The prompt layer accepts at most this many characters per context source
# (``core.prompt._MAX_DIRECT_CONTEXT_CHARS``); rendered excerpts never exceed it.
MAX_CONTEXT_CHARS_PER_SOURCE = 6000
DEFAULT_MAX_BYTES_PER_SOURCE = 1_000_000
DEFAULT_MAX_TOTAL_BYTES = 10_000_000
DEFAULT_MAX_CONTEXT_ENTRIES = 1_000
DEFAULT_MAX_CONTEXT_DEPTH = 8
MAX_SKIPPED_DIAGNOSTICS = 500
_MAX_LABEL_CHARS = 1024
_TRUNCATION_MARKER = "\n... [context truncated: {omitted} characters omitted]"
_MANIFEST_FIELDS = frozenset(
    {
        "include",
        "exclude",
        "max_chars_per_source",
        "max_bytes_per_source",
        "max_total_bytes",
        "max_context_entries",
        "max_context_depth",
        "on_source_failure",
        "excerpt_policy",
        "source_roles",
    }
)
_SOURCE_FAILURE_POLICIES = ("error", "skip")
_IGNORED_DIRECTORY_NAMES = frozenset({"__pycache__"})


class ContextLoadFailure(str, Enum):
    """Why problem context could not be loaded."""

    LINK = "context_link"
    NOT_A_DIRECTORY = "context_not_a_directory"
    MANIFEST_INVALID = "context_manifest_invalid"
    PATH_TRAVERSAL = "context_path_traversal"
    UNSAFE_PATH = "context_unsafe_path"
    SECRET_PATH = "context_secret_path"  # pragma: allowlist secret
    DUPLICATE_PATH = "context_duplicate_path"
    TOO_MANY_ENTRIES = "context_too_many_entries"
    TOO_DEEP = "context_too_deep"
    OVERSIZED = "context_source_oversized"
    TOTAL_OVERSIZED = "context_total_oversized"
    BINARY = "context_source_binary"
    NOT_UTF8 = "context_source_not_utf8"
    READ_ERROR = "context_source_read_error"
    HELD_OUT_COPY = "context_held_out_copy"
    PDF_EXTRACTION = "context_pdf_extraction"


# Per-source failures that ``on_source_failure: skip`` may turn into diagnostics.
_SKIPPABLE_FAILURES = frozenset(
    {
        ContextLoadFailure.OVERSIZED,
        ContextLoadFailure.BINARY,
        ContextLoadFailure.NOT_UTF8,
        ContextLoadFailure.READ_ERROR,
        ContextLoadFailure.PDF_EXTRACTION,
    }
)


class ContextLoadError(ValueError):
    """Problem context is unsafe or malformed; nothing from it was loaded."""

    def __init__(self, code: ContextLoadFailure, path: str, message: str) -> None:
        self.code = ContextLoadFailure(code)
        self.path = redact_sensitive_text(path)
        self.message = redact_sensitive_text(message)
        super().__init__(f"{self.code.value}: {self.path}: {self.message}")


def load_context_files(
    problem_dir: str | os.PathLike[str],
    *,
    held_out: HeldOutPartition | None = None,
    task_description: str = "",
) -> tuple[dict[str, str], list[dict], dict]:
    """Load ``<problem_dir>/context`` as ``(files, sources, policy)``.

    ``files`` maps NFC, POSIX, context-relative labels to redacted, bounded
    text.  ``sources`` holds one provenance record per loaded file and
    ``policy`` records the limits, patterns and skipped entries.
    ``task_description`` is the ranking query for ``excerpt_policy:
    bm25_chunks`` and is otherwise unused.
    """

    context_dir = Path(problem_dir) / CONTEXT_DIRNAME
    if is_path_link(context_dir):
        raise ContextLoadError(
            ContextLoadFailure.LINK, CONTEXT_DIRNAME, "context directory must not be a link"
        )
    if not context_dir.exists():
        return {}, [], {}
    if not context_dir.is_dir():
        raise ContextLoadError(
            ContextLoadFailure.NOT_A_DIRECTORY,
            CONTEXT_DIRNAME,
            "context must be a directory",
        )
    manifest = _load_manifest(context_dir)
    ranked = manifest["excerpt_policy"] == "bm25_chunks"
    # Without the optional pypdf extra, PDFs keep #253's unsupported_type skip.
    extensions = (
        (*CONTEXT_TEXT_EXTENSIONS, CONTEXT_PDF_EXTENSION)
        if ranked and _pdf_extra_available()
        else CONTEXT_TEXT_EXTENSIONS
    )
    held_out_digests = held_out.digests() if held_out is not None else {}

    files: dict[str, str] = {}
    sources: list[dict] = []
    skipped: list[dict] = []
    skipped_total = 0
    labels: dict[str, str] = {}
    total_bytes = 0

    def skip(rel: str, reason: str, **extra: object) -> None:
        nonlocal skipped_total
        skipped_total += 1
        if len(skipped) < MAX_SKIPPED_DIAGNOSTICS:
            skipped.append({"path": redact_sensitive_text(rel), "reason": reason, **extra})

    found, walk_skipped = _walk(context_dir, manifest)
    for rel, reason in walk_skipped:
        skip(rel, reason)
    for path, rel in found:
        if not _included(rel, manifest):
            skip(rel, "not_included")
            continue
        suffix = PurePosixPath(rel).suffix.lower()
        if suffix not in extensions:
            skip(rel, "unsupported_type")
            continue
        label = _context_label(rel)
        previous = labels.get(label)
        if previous is not None:
            raise ContextLoadError(
                ContextLoadFailure.DUPLICATE_PATH,
                rel,
                f"duplicates {previous!r} after Unicode normalization",
            )
        labels[label] = rel
        try:
            raw = _read_bounded(path, rel, manifest["max_bytes_per_source"])
            if suffix == CONTEXT_PDF_EXTENSION:
                text = _extract_pdf_text(raw, rel)
            else:
                text = _decode_text(raw, rel)
        except ContextLoadError as exc:
            if (
                manifest["on_source_failure"] == "skip"
                and exc.code in _SKIPPABLE_FAILURES
            ):
                skip(rel, exc.code.value)
                continue
            raise
        total_bytes += len(raw)
        if total_bytes > manifest["max_total_bytes"]:
            raise ContextLoadError(
                ContextLoadFailure.TOTAL_OVERSIZED,
                rel,
                f"context sources exceed max_total_bytes={manifest['max_total_bytes']}",
            )
        match = _held_out_match(raw, held_out_digests)
        if match is not None:
            raise ContextLoadError(
                ContextLoadFailure.HELD_OUT_COPY,
                rel,
                f"context source is a copy of held-out evidence {match!r}",
            )
        redacted = redact_sensitive_text(text)
        chunk_spans: list[dict[str, object]] | None = None
        if ranked:
            rendered, chunk_spans, truncated = ranked_excerpt(
                document_from_text(label, text, sha256=hashlib.sha256(raw).hexdigest()),
                query_text=task_description,
                max_chars=manifest["max_chars_per_source"],
            )
            omitted = max(0, len(redacted) - len(rendered)) if truncated else 0
        else:
            rendered, truncated, omitted = _excerpt(
                redacted, manifest["max_chars_per_source"]
            )
        files[label] = rendered
        source: dict[str, object] = {
            "path": label,
            "source_type": PurePosixPath(rel).suffix.lower().lstrip("."),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            "chars_original": len(text),
            "chars_rendered": len(rendered),
            "redacted": redacted != text,
            "truncated": truncated,
            "omitted_chars": omitted,
            "excerpt_policy": manifest["excerpt_policy"],
            "max_chars": manifest["max_chars_per_source"],
            "extraction_status": "ok",
        }
        role = manifest["source_roles"].get(rel)
        if role is not None:
            source["source_role"] = {"role": role}
        if chunk_spans is not None:
            # Spans index the decoded, newline-normalized source text; the
            # sha256 above still covers the exact source bytes.
            source["chunks"] = chunk_spans
            source["ranked"] = truncated
            if suffix == CONTEXT_PDF_EXTENSION:
                source["page_count"] = text.count(PDF_PAGE_SEPARATOR) + 1
        if label != rel:
            source["filesystem_path"] = rel
        sources.append(source)

    policy = {
        "schema": CONTEXT_POLICY_SCHEMA,
        "enabled": True,
        "manifest": manifest["manifest"],
        "include": list(manifest["include"]),
        "exclude": list(manifest["exclude"]),
        "extensions": list(extensions),
        "max_chars_per_source": manifest["max_chars_per_source"],
        "max_bytes_per_source": manifest["max_bytes_per_source"],
        "max_total_bytes": manifest["max_total_bytes"],
        "max_context_entries": manifest["max_context_entries"],
        "max_context_depth": manifest["max_context_depth"],
        "on_source_failure": manifest["on_source_failure"],
        "redaction": REDACTION_GRAMMAR_VERSION,
        "held_out_checked": held_out is not None,
        "selected_count": len(sources),
        "total_bytes": total_bytes,
        "skipped": skipped,
        "skipped_count": skipped_total,
        "skipped_truncated": skipped_total > len(skipped),
    }
    if ranked:
        policy["excerpt_policy"] = manifest["excerpt_policy"]
    return files, sources, policy


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def _load_manifest(context_dir: Path) -> dict:
    present = [name for name in CONTEXT_MANIFEST_NAMES if (context_dir / name).exists()
               or is_path_link(context_dir / name)]
    if len(present) > 1:
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID,
            CONTEXT_DIRNAME,
            f"use only one context manifest, found {present}",
        )
    raw: object = {}
    name: str | None = None
    if present:
        name = present[0]
        path = context_dir / name
        if is_path_link(path):
            raise ContextLoadError(
                ContextLoadFailure.LINK, name, "context manifest must not be a link"
            )
        if not path.is_file():
            raise ContextLoadError(
                ContextLoadFailure.MANIFEST_INVALID, name, "context manifest must be a file"
            )
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ContextLoadError(
                ContextLoadFailure.MANIFEST_INVALID,
                name,
                f"cannot read context manifest: {exc.__class__.__name__}",
            ) from exc
        try:
            raw = safe_load_unique(text) if text.strip() else {}
        except yaml.YAMLError as exc:
            raise ContextLoadError(
                ContextLoadFailure.MANIFEST_INVALID, name, redacted_yaml_error(exc)
            ) from exc
        if raw is None:
            raw = {}
    label = name or CONTEXT_DIRNAME
    if not isinstance(raw, Mapping) or not all(isinstance(key, str) for key in raw):
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID, label, "context manifest must be a mapping"
        )
    unknown = sorted(set(raw) - _MANIFEST_FIELDS)
    if unknown:
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID,
            label,
            f"unsupported context manifest fields {unknown}",
        )
    on_failure = raw.get("on_source_failure", "error")
    if on_failure not in _SOURCE_FAILURE_POLICIES:
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID,
            label,
            f"on_source_failure must be one of {list(_SOURCE_FAILURE_POLICIES)}",
        )
    excerpt_policy = raw.get("excerpt_policy", "head")
    if excerpt_policy not in CONTEXT_EXCERPT_POLICIES:
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID,
            label,
            f"excerpt_policy must be one of {list(CONTEXT_EXCERPT_POLICIES)}",
        )
    return {
        "manifest": name,
        "excerpt_policy": excerpt_policy,
        "source_roles": _source_roles(label, raw),
        "include": _patterns(label, raw, "include", ["**"]),
        "exclude": _patterns(label, raw, "exclude", []),
        "max_chars_per_source": _bounded_int(
            label, raw, "max_chars_per_source",
            MAX_CONTEXT_CHARS_PER_SOURCE, MAX_CONTEXT_CHARS_PER_SOURCE,
        ),
        "max_bytes_per_source": _bounded_int(
            label, raw, "max_bytes_per_source",
            DEFAULT_MAX_BYTES_PER_SOURCE, DEFAULT_MAX_BYTES_PER_SOURCE,
        ),
        "max_total_bytes": _bounded_int(
            label, raw, "max_total_bytes", DEFAULT_MAX_TOTAL_BYTES, DEFAULT_MAX_TOTAL_BYTES,
        ),
        "max_context_entries": _bounded_int(
            label, raw, "max_context_entries",
            DEFAULT_MAX_CONTEXT_ENTRIES, DEFAULT_MAX_CONTEXT_ENTRIES,
        ),
        "max_context_depth": _bounded_int(
            label, raw, "max_context_depth",
            DEFAULT_MAX_CONTEXT_DEPTH, DEFAULT_MAX_CONTEXT_DEPTH,
        ),
        "on_source_failure": on_failure,
    }


def _bounded_int(
    label: str, raw: Mapping[str, object], field: str, default: int, maximum: int
) -> int:
    value = raw.get(field, default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID,
            label,
            f"{field} must be an integer between 1 and {maximum}",
        )
    return value


def _source_roles(label: str, raw: Mapping[str, object]) -> dict[str, str]:
    value = raw.get("source_roles", {})
    if not isinstance(value, Mapping):
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID, label, "source_roles must be a mapping"
        )
    roles: dict[str, str] = {}
    normalized: set[str] = set()
    for path, role in value.items():
        if not isinstance(path, str):
            raise ContextLoadError(
                ContextLoadFailure.MANIFEST_INVALID, label, "source_roles keys must be paths"
            )
        if _unsafe_pattern(path):
            raise ContextLoadError(
                ContextLoadFailure.PATH_TRAVERSAL, label,
                "source_roles paths must stay inside the context directory",
            )
        for component in path.split("/"):
            _validate_component(component, path)
        normalized_path = _context_label(path)
        if normalized_path in normalized:
            raise ContextLoadError(
                ContextLoadFailure.DUPLICATE_PATH, path,
                "source_roles paths duplicate after Unicode normalization",
            )
        normalized.add(normalized_path)
        if not isinstance(role, str) or role not in CONTEXT_SOURCE_ROLES:
            raise ContextLoadError(
                ContextLoadFailure.MANIFEST_INVALID, label,
                f"source_roles values must be one of {sorted(CONTEXT_SOURCE_ROLES)}",
            )
        roles[path] = role
    return roles


def _patterns(
    label: str, raw: Mapping[str, object], field: str, default: list[str]
) -> list[str]:
    value = raw.get(field, default)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ContextLoadError(
            ContextLoadFailure.MANIFEST_INVALID,
            label,
            f"{field} must be a pattern or a list of patterns",
        )
    for pattern in value:
        if _unsafe_pattern(pattern):
            raise ContextLoadError(
                ContextLoadFailure.PATH_TRAVERSAL,
                label,
                f"{field} pattern {pattern!r} must stay inside the context directory",
            )
    return list(value)


def _unsafe_pattern(pattern: str) -> bool:
    if not pattern or pattern != pattern.strip() or "\\" in pattern or "\x00" in pattern:
        return True
    if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern):
        return True
    return any(part in {"", ".", ".."} for part in pattern.split("/"))


# ---------------------------------------------------------------------------
# Traversal
# ---------------------------------------------------------------------------


def _walk(
    context_dir: Path, manifest: Mapping[str, object]
) -> tuple[list[tuple[Path, str]], list[tuple[str, str]]]:
    """Regular files under *context_dir* (path-sorted) and skipped entries.

    Links anywhere below the context directory are rejected, not skipped.
    """

    max_entries = int(manifest["max_context_entries"])  # type: ignore[arg-type]
    max_depth = int(manifest["max_context_depth"])  # type: ignore[arg-type]
    seen = 0
    found: list[tuple[Path, str]] = []
    skipped: list[tuple[str, str]] = []
    pending: list[tuple[Path, tuple[str, ...]]] = [(context_dir, ())]
    while pending:
        directory, parts = pending.pop()
        try:
            names = sorted(os.listdir(directory))
        except OSError as exc:
            raise ContextLoadError(
                ContextLoadFailure.READ_ERROR,
                "/".join(parts) or CONTEXT_DIRNAME,
                f"cannot list context directory: {exc.__class__.__name__}",
            ) from exc
        subdirs: list[tuple[Path, tuple[str, ...]]] = []
        for name in names:
            child_parts = (*parts, name)
            rel = "/".join(child_parts)
            if not parts and name in CONTEXT_MANIFEST_NAMES:
                continue
            seen += 1
            if seen > max_entries:
                raise ContextLoadError(
                    ContextLoadFailure.TOO_MANY_ENTRIES,
                    rel,
                    f"context has more than max_context_entries={max_entries} entries",
                )
            _validate_component(name, rel)
            child = directory / name
            if is_path_link(child):
                raise ContextLoadError(
                    ContextLoadFailure.LINK, rel, "context entries must not be links"
                )
            if name.startswith("."):
                skipped.append((rel, "hidden"))
                continue
            if name in _IGNORED_DIRECTORY_NAMES:
                skipped.append((rel, "ignored"))
                continue
            if _excluded(rel, manifest):
                skipped.append((rel, "excluded"))
                continue
            if child.is_dir():
                if len(child_parts) >= max_depth:
                    raise ContextLoadError(
                        ContextLoadFailure.TOO_DEEP,
                        rel,
                        f"context nests deeper than max_context_depth={max_depth}",
                    )
                subdirs.append((child, child_parts))
            elif child.is_file():
                found.append((child, rel))
            else:
                raise ContextLoadError(
                    ContextLoadFailure.UNSAFE_PATH,
                    rel,
                    "context entries must be regular files or directories",
                )
        pending.extend(reversed(subdirs))
    found.sort(key=lambda item: item[1])
    return found, skipped


def _validate_component(name: str, rel: str) -> None:
    if redact_sensitive_text(rel) != rel:
        raise ContextLoadError(
            ContextLoadFailure.SECRET_PATH, rel, "context paths must not contain secret-like text"
        )
    if (
        name != name.lstrip(" ")
        or (name.endswith((".", " ")) and not name.startswith("."))
        or is_windows_reserved_name(name)
        or any(_unsafe_char(char) for char in name)
        or len(rel) > _MAX_LABEL_CHARS
    ):
        raise ContextLoadError(
            ContextLoadFailure.UNSAFE_PATH, rel, "context path is not a portable, safe label"
        )


def _unsafe_char(char: str) -> bool:
    category = unicodedata.category(char)
    return (
        ord(char) < 32
        or ord(char) == 127
        or char in '\\:*?"<>|'
        or category in {"Cf", "Cs"}
        or (category == "Zs" and char != " ")
    )


def _context_label(rel: str) -> str:
    label = unicodedata.normalize("NFC", rel)
    if unicodedata.normalize("NFKC", label) != label:
        raise ContextLoadError(
            ContextLoadFailure.UNSAFE_PATH,
            rel,
            "context path must be Unicode compatibility-stable",
        )
    return label


def _matches(rel: str, pattern: str) -> bool:
    if pattern in {"**", "**/*"}:
        return True
    if pattern.startswith("**/") and _matches_parts(rel.split("/"), pattern[3:].split("/")):
        return True
    return _matches_parts(rel.split("/"), pattern.split("/"))


def _matches_parts(parts: list[str], pattern: list[str]) -> bool:
    if not pattern:
        return not parts
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(_matches_parts(parts[index:], rest) for index in range(len(parts) + 1))
    if not parts or not fnmatch.fnmatchcase(parts[0], head):
        return False
    return _matches_parts(parts[1:], rest)


def _excluded(rel: str, manifest: Mapping[str, object]) -> bool:
    patterns = manifest["exclude"]
    assert isinstance(patterns, list)
    return any(
        _matches(rel, pattern) or _matches_parts(rel.split("/"), [*pattern.split("/"), "**"])
        for pattern in patterns
    )


def _included(rel: str, manifest: Mapping[str, object]) -> bool:
    patterns = manifest["include"]
    assert isinstance(patterns, list)
    return any(_matches(rel, pattern) for pattern in patterns)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _read_bounded(path: Path, rel: str, max_bytes: int) -> bytes:
    try:
        size = path.stat().st_size
        if size > max_bytes:
            raise ContextLoadError(
                ContextLoadFailure.OVERSIZED,
                rel,
                f"context source has {size} bytes, above max_bytes_per_source={max_bytes}",
            )
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except ContextLoadError:
        raise
    except OSError as exc:
        raise ContextLoadError(
            ContextLoadFailure.READ_ERROR,
            rel,
            f"cannot read context source: {exc.__class__.__name__}",
        ) from exc
    if len(raw) > max_bytes:
        raise ContextLoadError(
            ContextLoadFailure.OVERSIZED,
            rel,
            f"context source grew above max_bytes_per_source={max_bytes}",
        )
    return raw


def _decode_text(raw: bytes, rel: str) -> str:
    if b"\x00" in raw:
        raise ContextLoadError(
            ContextLoadFailure.BINARY, rel, "context source looks binary (contains NUL bytes)"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContextLoadError(
            ContextLoadFailure.NOT_UTF8,
            rel,
            f"context source is not UTF-8 text (byte offset {exc.start})",
        ) from exc
    if text.startswith("﻿"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _pdf_extra_available() -> bool:
    try:
        return importlib.util.find_spec("pypdf") is not None
    except (ImportError, ValueError):
        return False


def _extract_pdf_text(raw: bytes, rel: str) -> str:
    try:
        pages = extract_pdf_pages(raw, display_path=rel)
    except ContextRetrievalError as exc:
        raise ContextLoadError(
            ContextLoadFailure.PDF_EXTRACTION, rel, str(exc)
        ) from exc
    return PDF_PAGE_SEPARATOR.join(pages)


def _held_out_match(raw: bytes, digests: Mapping[str, str]) -> str | None:
    if not digests:
        return None
    for candidate in (raw, raw.replace(b"\r\n", b"\n")):
        match = digests.get(hashlib.sha256(candidate).hexdigest())
        if match is not None:
            return match
    return None


def _excerpt(text: str, max_chars: int) -> tuple[str, bool, int]:
    """Head excerpt of *text* whose rendered length, marker included, is <= max_chars."""

    if len(text) <= max_chars:
        return text, False, 0
    # The marker for the largest possible omission is the longest marker, so
    # reserving its length always leaves room for the real one.
    keep = max(0, max_chars - len(_TRUNCATION_MARKER.format(omitted=len(text))))
    omitted = len(text) - keep
    rendered = text[:keep] + _TRUNCATION_MARKER.format(omitted=omitted)
    if len(rendered) > max_chars:
        return text[:max_chars], True, len(text) - max_chars
    return rendered, True, omitted
