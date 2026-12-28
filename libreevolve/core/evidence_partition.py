"""Public vs held-out evidence partitions and their isolation checks.

A problem directory may hold held-out evidence in ``<problem>/held_out/``.
Files there are labeled :attr:`EvidencePartition.HELD_OUT`; everything a
search-time candidate, validator or prompt sees is :attr:`EvidencePartition.PUBLIC`.

The loader and the evaluator enforce the split with the checks below:

* the held-out tree may not contain links, and seed workspaces, the task
  description and context files may not embed held-out bytes
  (:func:`verify_prompt_material`, :func:`verify_seed_workspaces`);
* search-time evaluator data and companion modules may not resolve into the
  held-out tree (:func:`require_public_paths`), so the evaluator runner's
  problem-scope ``open`` hook keeps refusing those reads;
* a materialized candidate workspace may not nest with the held-out tree, link
  into it, or carry a byte-identical copy of a held-out file
  (:func:`verify_workspace_isolation`);
* search-time scores are public evidence only. A problem with a held-out
  partition may not declare a held-out-labeled metric
  (:func:`require_public_metric_schema`), and a search-time evaluator result
  that reports one is rejected before stage thresholds, sequential stopping,
  gates, selection or archive admission can read it
  (:func:`require_public_metrics`). The raw evaluator payload is scanned
  before schema conversion (:func:`require_public_result_payload`), so an
  undeclared held-out field fails closed with a label-free reason instead of
  being quoted back as a malformed result, and output text carrying a
  held-out label is discarded (:func:`text_has_held_out_label`);
* held-out files are never evaluator companion sources, so their bytes do not
  change evaluator provenance, evaluation-cache identities or prompts.

These are fail-closed checks on paths, links and bytes. Local subprocess
execution is still not a security sandbox: code that bypasses Python's
``open`` (for example ``os.open`` or native code) is not stopped by them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
import hashlib
import os
from pathlib import Path
import re

from libreevolve.core.path_utils import is_path_link

_ALLOW_MISSING = getattr(os.path, "ALLOW_MISSING", None)
HELD_OUT_DIRNAME = "held_out"
# Held-out text shorter than this (after stripping) is too generic to treat a
# substring match in prompt material as a leak.
MIN_PROMPT_LEAK_CHARS = 16
MAX_HELD_OUT_FILES = 10_000
# A metric name is labeled held-out when one of its words starts with one of
# these markers, or two adjacent words spell one ("held_out", "HoldOut").
# Search-time code never consumes such a metric.
HELD_OUT_METRIC_MARKERS = ("heldout", "holdout")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
# An acronym followed by a title-case word: ``AUCHeldOut`` -> ``AUC_HeldOut``.
_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
# A label-like token in free text (output streams, nested string values).
_LABEL_TOKEN = re.compile(r"[A-Za-z0-9_.\-]+")
# Nested raw evaluator results are scanned to this depth; deeper nesting is
# itself treated as unreadable and fails closed.
MAX_RESULT_SCAN_DEPTH = 32
_METRIC_NAME_WORD = re.compile(r"[0-9a-z]+")


class EvidencePartition(str, Enum):
    PUBLIC = "public"
    HELD_OUT = "held_out"


@dataclass(frozen=True)
class EvidenceMetadata:
    """An opaque record identifier and its declared partition."""

    record_id: str
    partition: EvidencePartition

    def __post_init__(self) -> None:
        if not isinstance(self.record_id, str) or not self.record_id.strip():
            raise ValueError("record_id must be a non-empty string")
        if not isinstance(self.partition, EvidencePartition):
            raise ValueError("partition must be an EvidencePartition")


def require_matching_metadata(expected: EvidenceMetadata, actual: EvidenceMetadata) -> None:
    """Reject a record identity or partition mismatch; do not infer trust from labels."""
    if not isinstance(expected, EvidenceMetadata) or not isinstance(actual, EvidenceMetadata):
        raise ValueError("both values must be EvidenceMetadata")
    if expected != actual:
        raise ValueError("evidence metadata mismatch")


class HeldOutIsolationError(ValueError):
    """Held-out evidence would become readable by search-time code or prompts."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class HeldOutRecord:
    metadata: EvidenceMetadata
    sha256: str
    normalized_sha256: str
    size: int


@dataclass(frozen=True)
class HeldOutPartition:
    """The held-out tree of one problem, hashed once at load time."""

    root: Path
    records: tuple[HeldOutRecord, ...]
    prompt_fragments: tuple[tuple[str, str], ...]

    @property
    def canonical_root(self) -> Path:
        return _canonical(self.root)

    def digests(self) -> dict[str, str]:
        """Map each raw and newline-normalized SHA-256 to its record id."""
        found: dict[str, str] = {}
        for record in self.records:
            if record.size == 0:
                continue
            found.setdefault(record.sha256, record.metadata.record_id)
            found.setdefault(record.normalized_sha256, record.metadata.record_id)
        return found

    def contains(self, path: str | os.PathLike[str]) -> bool:
        return _within(_canonical(Path(path)), self.canonical_root)

    def summary(self) -> dict:
        return {
            "root": HELD_OUT_DIRNAME,
            "partition": EvidencePartition.HELD_OUT.value,
            "file_count": len(self.records),
            "records": [record.metadata.record_id for record in self.records],
        }


def discover_held_out_partition(problem_dir: str | os.PathLike[str]) -> HeldOutPartition | None:
    """Hash ``<problem_dir>/held_out`` or return ``None`` when it is absent.

    Links anywhere in the tree are rejected rather than followed, so a
    held-out label can never point at public data or the other way round.
    """
    root = Path(problem_dir) / HELD_OUT_DIRNAME
    if is_path_link(root):
        raise HeldOutIsolationError(
            "held_out_link", f"held-out directory must not be a link: {root}"
        )
    if not root.exists():
        return None
    if not root.is_dir():
        raise HeldOutIsolationError(
            "held_out_not_directory", f"held-out path must be a directory: {root}"
        )
    records: list[HeldOutRecord] = []
    fragments: list[tuple[str, str]] = []
    for path in _walk_files(root):
        if len(records) >= MAX_HELD_OUT_FILES:
            raise HeldOutIsolationError(
                "held_out_too_many_files",
                f"held-out directory holds more than {MAX_HELD_OUT_FILES} files",
            )
        rel = path.relative_to(root).as_posix()
        raw = path.read_bytes()
        normalized = _normalize_newlines(raw)
        records.append(
            HeldOutRecord(
                metadata=EvidenceMetadata(rel, EvidencePartition.HELD_OUT),
                sha256=hashlib.sha256(raw).hexdigest(),
                normalized_sha256=hashlib.sha256(normalized).hexdigest(),
                size=len(raw),
            )
        )
        try:
            text = normalized.decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if len(text) >= MIN_PROMPT_LEAK_CHARS:
            fragments.append((rel, text))
    return HeldOutPartition(
        root=root.absolute(),
        records=tuple(records),
        prompt_fragments=tuple(fragments),
    )


def verify_prompt_material(
    partition: HeldOutPartition | None, material: Mapping[str, object]
) -> None:
    """Reject prompt text (task description, seeds, context) that embeds held-out text."""
    if partition is None:
        return
    for label, text in material.items():
        if isinstance(text, (bytes, bytearray)):
            try:
                text = bytes(text).decode("utf-8")
            except UnicodeDecodeError:
                continue
        if not isinstance(text, str):
            continue
        haystack = text.replace("\r\n", "\n")
        for record_id, fragment in partition.prompt_fragments:
            if fragment in haystack:
                raise HeldOutIsolationError(
                    "held_out_prompt_leak",
                    f"{label} embeds held-out evidence {record_id!r}; held-out "
                    "data must stay out of prompts",
                )


def verify_seed_workspaces(
    partition: HeldOutPartition | None,
    seed_dir: Path,
    workspaces: Iterable[object],
) -> None:
    """Reject seed directories that nest with held-out data or copy its files."""
    if partition is None:
        return
    seed_canonical = _canonical(seed_dir)
    held_root = partition.canonical_root
    if _within(seed_canonical, held_root) or _within(held_root, seed_canonical):
        raise HeldOutIsolationError(
            "held_out_seed_overlap",
            "initial_programs and held_out must be disjoint directories",
        )
    digests = partition.digests()
    for index, workspace in enumerate(workspaces):
        files = getattr(workspace, "files", {})
        for rel, content in files.items():
            match = _content_digest_match(content, digests)
            if match is not None:
                raise HeldOutIsolationError(
                    "held_out_seed_copy",
                    f"seed workspace {index} file {rel!r} is a copy of held-out "
                    f"evidence {match!r}",
                )
        for item in getattr(workspace, "static_files", ()):
            digest = str(item.get("sha256", ""))
            if digest in digests:
                raise HeldOutIsolationError(
                    "held_out_seed_copy",
                    f"seed workspace {index} static file {item.get('path')!r} is a "
                    f"copy of held-out evidence {digests[digest]!r}",
                )


def held_out_root(problem_dir: str | os.PathLike[str]) -> Path:
    """The canonical held-out root of a problem, whether or not it exists."""
    return _canonical(Path(problem_dir) / HELD_OUT_DIRNAME)


def require_public_paths(
    problem_dir: str | os.PathLike[str],
    paths: Iterable[str | os.PathLike[str]],
    *,
    label: str,
    reject_resolution_errors: bool = False,
) -> None:
    """Fail closed when a search-time dependency resolves into held-out data.

    The check is on canonical paths, so it holds whether or not the held-out
    directory exists yet and needs no hashing per evaluation. With
    reject_resolution_errors, only missing components are tolerated.
    """
    canonical = _canonical_allow_missing if reject_resolution_errors else _canonical
    root = canonical(Path(problem_dir) / HELD_OUT_DIRNAME)
    for path in paths:
        if _within(canonical(Path(path)), root):
            raise HeldOutIsolationError(
                "held_out_dependency",
                f"{label} must not resolve into the held-out partition: "
                f"{Path(path).name}",
            )


def verify_workspace_isolation(
    partition: HeldOutPartition | None, workspace_root: str | os.PathLike[str]
) -> None:
    """Check a materialized candidate workspace cannot reach held-out bytes."""
    if partition is None:
        return
    root = Path(workspace_root)
    ws = _canonical(root)
    held_root = partition.canonical_root
    if _within(ws, held_root) or _within(held_root, ws):
        raise HeldOutIsolationError(
            "held_out_workspace_overlap",
            "candidate workspace and held-out partition must be disjoint",
        )
    digests = partition.digests()
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(current) / name
            if is_path_link(path) and partition.contains(path):
                raise HeldOutIsolationError(
                    "held_out_workspace_link",
                    f"candidate workspace entry {path.relative_to(root).as_posix()!r} "
                    "links into the held-out partition",
                )
        for name in filenames:
            path = Path(current) / name
            if is_path_link(path) or not path.is_file():
                continue
            match = _content_digest_match(path.read_bytes(), digests)
            if match is not None:
                raise HeldOutIsolationError(
                    "held_out_workspace_copy",
                    f"candidate workspace file {path.relative_to(root).as_posix()!r} "
                    f"is a copy of held-out evidence {match!r}",
                )
        dirnames[:] = [name for name in dirnames if not is_path_link(Path(current) / name)]


def is_held_out_metric_name(name: object) -> bool:
    """Whether ``name`` labels a metric as held-out evidence.

    Words are split on separators, camelCase and acronym-to-title-case
    boundaries, so ``held_out_score``, ``HoldOut-Accuracy``, ``test.heldout``
    and ``AUCHeldOutScore`` are held-out labels while ``threshold_out`` and
    ``household`` are not.
    """
    if not isinstance(name, str):
        return False
    split = _ACRONYM_BOUNDARY.sub(r"\1_\2", _CAMEL_BOUNDARY.sub(r"\1_\2", name))
    words = _METRIC_NAME_WORD.findall(split.casefold())
    candidates = [*words, *(a + b for a, b in zip(words, words[1:]))]
    return any(word.startswith(HELD_OUT_METRIC_MARKERS) for word in candidates)


def held_out_metric_names(metrics: Mapping[str, object] | None) -> tuple[str, ...]:
    """The held-out-labeled keys of ``metrics``, sorted."""
    if not isinstance(metrics, Mapping):
        return ()
    return tuple(sorted(str(key) for key in metrics if is_held_out_metric_name(key)))


def require_public_metric_schema(
    partition: HeldOutPartition | None, metric_names: Iterable[object]
) -> None:
    """Reject a problem that declares a held-out metric as a search objective.

    Declared metrics feed fitness, constraints, stage thresholds and archive
    descriptors, so a held-out label there would put held-out results in the
    search loop. A no-op when the problem has no held-out partition.
    """
    if partition is None:
        return
    leaked = sorted({str(name) for name in metric_names if is_held_out_metric_name(name)})
    if leaked:
        raise HeldOutIsolationError(
            "held_out_metric_declared",
            f"{len(leaked)} declared search metric(s) carry a held-out label; "
            "held-out results may not drive fitness, stopping or selection",
        )


def require_public_metrics(
    partition: HeldOutPartition | None,
    metrics: Mapping[str, object] | None,
    *,
    label: str,
) -> None:
    """Reject search-time metrics that report held-out results.

    Called on every evaluator attempt before thresholds, sequential stopping,
    gates or the archive see it. The error names a count, never the metric
    names, because a crafted name could itself carry held-out text. A no-op
    when the problem has no held-out partition.
    """
    if partition is None:
        return
    leaked = held_out_metric_names(metrics)
    if leaked:
        raise HeldOutIsolationError(
            "held_out_metric_leak",
            f"{label} reported {len(leaked)} held-out-labeled metric(s); "
            "search-time scores must come from the public partition only",
        )


def text_has_held_out_label(text: object) -> bool:
    """Whether free text (an output stream, a message) carries a held-out label."""
    if not isinstance(text, str) or not text:
        return False
    return any(is_held_out_metric_name(token) for token in _LABEL_TOKEN.findall(text))


def count_held_out_labels(value: object, *, max_depth: int = MAX_RESULT_SCAN_DEPTH) -> int:
    """Count held-out labels in a raw nested evaluator result.

    Mapping keys are checked as metric names and string values (and keys) as
    free text, at every nesting level. Nesting deeper than ``max_depth`` counts
    as one label so an unreadable payload fails closed.
    """
    found = 0
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth:
            found += 1
            continue
        if isinstance(item, Mapping):
            for key, child in item.items():
                if is_held_out_metric_name(key) or text_has_held_out_label(key):
                    found += 1
                stack.append((child, depth + 1))
        elif isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
        elif text_has_held_out_label(item):
            found += 1
    return found


def require_public_result_payload(
    partition: HeldOutPartition | None,
    raw: object,
    *,
    label: str,
) -> None:
    """Reject a raw evaluator result that carries a held-out label anywhere.

    Runs on the raw payload before schema conversion, so an undeclared
    held-out field fails as an isolation violation rather than as a malformed
    result whose diagnostics would quote it. The error names a count only. A
    no-op when the problem has no held-out partition.
    """
    if partition is None:
        return
    leaked = count_held_out_labels(raw)
    if leaked:
        raise HeldOutIsolationError(
            "held_out_result_leak",
            f"{label} returned {leaked} held-out-labeled result field(s); "
            "search-time results must come from the public partition only",
        )


def _walk_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(current) / name
            if is_path_link(path):
                raise HeldOutIsolationError(
                    "held_out_link",
                    f"held-out directory must not contain links: "
                    f"{path.relative_to(root).as_posix()}",
                )
        dirnames.sort()
        for name in sorted(filenames):
            found.append(Path(current) / name)
    return found


def _content_digest_match(content: object, digests: Mapping[str, str]) -> str | None:
    if not digests:
        return None
    if isinstance(content, str):
        raw = content.encode("utf-8")
    elif isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
    else:
        return None
    for candidate in (raw, _normalize_newlines(raw)):
        match = digests.get(hashlib.sha256(candidate).hexdigest())
        if match is not None:
            return match
    return None


def _normalize_newlines(raw: bytes) -> bytes:
    return raw.replace(b"\r\n", b"\n")


def _canonical_allow_missing(path: Path) -> Path:
    """Resolve aliases without suppressing loops, access errors or invalid parents."""
    if _ALLOW_MISSING is not None:
        resolved = os.path.realpath(path, strict=_ALLOW_MISSING)
    else:
        resolved = _resolve_allow_missing(path)
    name = os.path.normcase(resolved)
    # Windows readlink can introduce an extended path prefix on only one
    # side of the comparison, particularly for a dangling directory link.
    if os.name == "nt":
        if name.startswith("\\\\?\\unc\\"):
            name = "\\\\" + name[8:]
        else:
            name = name.removeprefix("\\\\?\\")
    return Path(name)


def _resolve_allow_missing(path: Path) -> Path:
    """Compatibility for Python releases before the ALLOW_MISSING backport."""
    # Windows collapses parent components before following links. POSIX must
    # preserve them until the preceding link has been resolved.
    if os.name == "nt":
        path = Path(os.path.abspath(path))
    try:
        return Path(os.path.realpath(path, strict=True))
    except FileNotFoundError:
        if path == path.parent:
            raise

    parent = _resolve_allow_missing(path.parent)
    if path.name == "..":
        return parent.parent
    child = parent / path.name
    try:
        child.lstat()
    except FileNotFoundError:
        return child
    # A dangling link can point to a yet-to-be-created held-out file.
    if is_path_link(child):
        return _resolve_allow_missing(parent / child.readlink())
    return child


def _canonical(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(path)))


def _within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path), str(root)]) == str(root)
    except ValueError:
        return False
