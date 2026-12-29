"""Offline, read-only audit of deterministic ids and two-run replay equality.

Two seeded runs fed identical mocked LLM responses should write identical
program ids, prompt ids, lineage and archive events. This module checks that
from saved run directories alone:

* :func:`audit_run_identifiers` classifies every program and prompt id in one
  run (content-addressed, legacy UUID4 hex, or opaque) and checks lineage and
  prompt references.
* :func:`audit_replay_pair` compares two runs artifact by artifact. Measured
  values (wall-clock timestamps, elapsed seconds), ``run_id`` and the manifest's
  per-artifact byte counts and digests are declared volatile and projected out.
  Every other difference is a typed finding with a stable JSON path.

The audit never writes, renames or repairs recorded artifacts, makes no model
requests and starts no subprocesses. Its report holds no timestamps or absolute
paths, so the same inputs always produce the same report.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path

from libreevolve.core.jsonl import reject_duplicate_json_object_names
from libreevolve.core.meta_prompt import (
    PROMPT_ID_SCHEME_LEGACY_UUID4,
    PROMPT_ID_SCHEME_OPAQUE,
    prompt_id_scheme,
)
from libreevolve.core.path_utils import is_path_link
from libreevolve.population.program import (
    PROGRAM_ID_SCHEME_LEGACY_UUID4,
    PROGRAM_ID_SCHEME_OPAQUE,
    program_id_scheme,
)

REPLAY_AUDIT_REPORT_SCHEMA = "libreevolve.replay_audit_report.v1"
RUN_IDENTIFIER_AUDIT_SCHEMA = "libreevolve.run_identifier_audit.v1"

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"
_SEVERITY_ORDER = {SEVERITY_ERROR: 0, SEVERITY_WARNING: 1, SEVERITY_INFO: 2}

# Finding codes. ``error`` findings make a report not ``ok``.
FINDING_ARTIFACT_MISSING = "artifact_missing"
FINDING_ARTIFACT_UNREADABLE = "artifact_unreadable"
FINDING_ARTIFACT_LINKED = "artifact_linked"
FINDING_ARTIFACT_TOO_LARGE = "artifact_too_large"
FINDING_RECORD_COUNT_DRIFT = "record_count_drift"
FINDING_IDENTITY_DRIFT = "identity_drift"
FINDING_CONTENT_DRIFT = "content_drift"
FINDING_ENVIRONMENT_DRIFT = "environment_drift"
FINDING_BYTES_DRIFT = "bytes_drift"
FINDING_DIGEST_MISMATCH = "digest_mismatch"
FINDING_LEGACY_UUID4_ID = "legacy_uuid4_id"
FINDING_OPAQUE_ID = "opaque_id"
FINDING_DUPLICATE_PROGRAM_ID = "duplicate_program_id"
FINDING_UNKNOWN_PARENT_ID = "unknown_parent_id"
FINDING_UNKNOWN_PROMPT_ID = "unknown_prompt_id"

FINDING_SEVERITIES: Mapping[str, str] = {
    FINDING_ARTIFACT_MISSING: SEVERITY_ERROR,
    FINDING_ARTIFACT_UNREADABLE: SEVERITY_ERROR,
    FINDING_ARTIFACT_LINKED: SEVERITY_ERROR,
    FINDING_ARTIFACT_TOO_LARGE: SEVERITY_ERROR,
    FINDING_RECORD_COUNT_DRIFT: SEVERITY_ERROR,
    FINDING_IDENTITY_DRIFT: SEVERITY_ERROR,
    FINDING_CONTENT_DRIFT: SEVERITY_ERROR,
    # Hashes of absolute problem or log paths differ when two runs live in
    # different directories. That is environment input, not id drift.
    FINDING_ENVIRONMENT_DRIFT: SEVERITY_WARNING,
    FINDING_BYTES_DRIFT: SEVERITY_ERROR,
    FINDING_DIGEST_MISMATCH: SEVERITY_ERROR,
    FINDING_LEGACY_UUID4_ID: SEVERITY_INFO,
    FINDING_OPAQUE_ID: SEVERITY_WARNING,
    FINDING_DUPLICATE_PROGRAM_ID: SEVERITY_ERROR,
    FINDING_UNKNOWN_PARENT_ID: SEVERITY_WARNING,
    FINDING_UNKNOWN_PROMPT_ID: SEVERITY_WARNING,
}

# Volatile-field rules: keys whose values are measured at run time and can
# never replay byte for byte. Limits such as ``max_runtime_seconds`` are
# configuration and stay compared.
VOLATILE_RULE_WALL_CLOCK = "wall_clock_timestamp"
VOLATILE_RULE_MEASURED_DURATION = "measured_duration"
VOLATILE_RULE_RUN_ID = "run_id"
VOLATILE_RULE_MANIFEST_ARTIFACT_DIGEST = "manifest_artifact_digest"

WALL_CLOCK_KEYS = frozenset(
    {
        "aborted_at",
        "applied_at",
        "completed_at",
        "created_at",
        "expires_at",
        "finished_at",
        "manifest_checked_at",
        "started_at",
        "stopped_at",
        "updated_at",
    }
)
MEASURED_DURATION_KEYS = frozenset(
    {
        "cpu_seconds",
        "elapsed",
        "elapsed_sec",
        "elapsed_seconds",
        "evaluator_seconds",
        "gpu_seconds",
        "latency",
        "llm_seconds",
        "normalized_latency",
        "prior_runtime_seconds",
        "runtime_seconds",
        "source_elapsed_sec",
        "wall_clock_seconds",
        "wall_seconds",
    }
)
# Fields whose value hashes an absolute filesystem path.
ENVIRONMENT_KEYS = frozenset(
    {
        "cache_key_sha256",
        "evaluator_contract_sha256",
        "path_hash",
        "root_hash",
        "validate_path_hash",
    }
)
IDENTITY_KEYS = frozenset(
    {
        "call_id",
        "candidate_id",
        "id",
        "lineage",
        "parent_id",
        "program_id",
        "prompt_id",
        "prompt_program_id",
        "source_program_id",
    }
)

# Text artifacts compared byte for byte; everything else under the run
# directory is read as JSON or JSONL.
_BYTE_ARTIFACT_SUFFIXES = frozenset({".py", ".txt", ".md", ".html"})
DEFAULT_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
_MAX_FINDINGS_PER_ARTIFACT = 200
# Keep recursive projection, comparison and canonical JSON encoding well below
# Python's recursion limit, regardless of the input document size.
_MAX_JSON_NESTING = 100


@dataclass(frozen=True, order=True)
class ReplayFinding:
    """One typed audit finding. ``path`` is a JSON-pointer-like location."""

    severity: str
    code: str
    artifact: str
    path: str
    detail: str = ""

    def __post_init__(self) -> None:
        expected = FINDING_SEVERITIES.get(self.code)
        if expected is None:
            raise ValueError(f"unknown replay finding code {self.code!r}")
        if self.severity != expected:
            raise ValueError(
                f"replay finding {self.code!r} has severity {expected!r}, not {self.severity!r}"
            )

    def sort_key(self) -> tuple:
        return (_SEVERITY_ORDER[self.severity], self.artifact, self.path, self.code, self.detail)

    def to_record(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "code": self.code,
            "artifact": self.artifact,
            "path": self.path,
            "detail": self.detail,
        }


def _finding(code: str, artifact: str, path: str = "", detail: str = "") -> ReplayFinding:
    return ReplayFinding(FINDING_SEVERITIES[code], code, artifact, path, detail)


def _sorted_findings(findings: Iterable[ReplayFinding]) -> tuple[ReplayFinding, ...]:
    return tuple(sorted(set(findings), key=ReplayFinding.sort_key))


@dataclass(frozen=True)
class ReplayDigests:
    """Volatile-free digests of the identity-bearing streams of one run."""

    program_ids: str
    lineage: str
    prompt_ids: str
    archive_events: str

    def to_record(self) -> dict[str, str]:
        return {
            "program_ids": self.program_ids,
            "lineage": self.lineage,
            "prompt_ids": self.prompt_ids,
            "archive_events": self.archive_events,
        }


@dataclass(frozen=True)
class RunIdentifierAudit:
    """Id classification and reference checks for one saved run."""

    program_id_schemes: Mapping[str, int]
    prompt_id_schemes: Mapping[str, int]
    digests: ReplayDigests
    findings: tuple[ReplayFinding, ...]

    @property
    def ok(self) -> bool:
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    def to_record(self) -> dict[str, object]:
        return {
            "schema": RUN_IDENTIFIER_AUDIT_SCHEMA,
            "ok": self.ok,
            "program_id_schemes": dict(sorted(self.program_id_schemes.items())),
            "prompt_id_schemes": dict(sorted(self.prompt_id_schemes.items())),
            "digests": self.digests.to_record(),
            "findings": [f.to_record() for f in self.findings],
        }


@dataclass(frozen=True)
class ReplayAuditReport:
    """Result of comparing two runs that were meant to replay identically."""

    artifacts_compared: tuple[str, ...]
    ignored_volatile: Mapping[str, int]
    left: RunIdentifierAudit
    right: RunIdentifierAudit
    findings: tuple[ReplayFinding, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    @property
    def digests_match(self) -> bool:
        return self.left.digests == self.right.digests

    def to_record(self) -> dict[str, object]:
        return {
            "schema": REPLAY_AUDIT_REPORT_SCHEMA,
            "ok": self.ok,
            "digests_match": self.digests_match,
            "artifacts_compared": list(self.artifacts_compared),
            "ignored_volatile": dict(sorted(self.ignored_volatile.items())),
            "left": self.left.to_record(),
            "right": self.right.to_record(),
            "findings": [f.to_record() for f in self.findings],
        }


class _ReadFailure(Exception):
    def __init__(self, finding: ReplayFinding) -> None:
        super().__init__(finding.detail)
        self.finding = finding


def _read_bytes(path: Path, artifact: str, max_bytes: int) -> bytes:
    if is_path_link(path):
        raise _ReadFailure(_finding(FINDING_ARTIFACT_LINKED, artifact, "", "artifact is a link"))
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise _ReadFailure(
            _finding(FINDING_ARTIFACT_UNREADABLE, artifact, "", type(exc).__name__)
        ) from exc
    if size > max_bytes:
        raise _ReadFailure(
            _finding(FINDING_ARTIFACT_TOO_LARGE, artifact, "", f"{size} bytes > {max_bytes}")
        )
    try:
        with path.open("rb") as handle:
            return handle.read(max_bytes + 1)
    except OSError as exc:
        raise _ReadFailure(
            _finding(FINDING_ARTIFACT_UNREADABLE, artifact, "", type(exc).__name__)
        ) from exc


def _reject_constant(value: str) -> object:
    raise ValueError(f"non-finite JSON number {value}")


def _finite_float(value: str) -> float:
    decoded = float(value)
    if not math.isfinite(decoded):
        raise ValueError("non-finite JSON number")
    return decoded


def _loads(text: str) -> object:
    return json.loads(
        text,
        object_pairs_hook=reject_duplicate_json_object_names,
        parse_constant=_reject_constant,
        parse_float=_finite_float,
    )


def _within_json_nesting_limit(value: object) -> bool:
    """Check JSON containers iteratively before any recursive processing."""
    pending: list[tuple[object, int]] = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        if isinstance(current, Mapping):
            depth += 1
            if depth > _MAX_JSON_NESTING:
                return False
            pending.extend((child, depth) for child in current.values())
        elif isinstance(current, list):
            depth += 1
            if depth > _MAX_JSON_NESTING:
                return False
            pending.extend((child, depth) for child in current)
    return True


def _read_records(path: Path, artifact: str, max_bytes: int) -> list[object]:
    """JSON documents become one record; JSONL becomes one record per line."""
    raw = _read_bytes(path, artifact, max_bytes)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _ReadFailure(
            _finding(FINDING_ARTIFACT_UNREADABLE, artifact, "", "not UTF-8")
        ) from exc

    is_jsonl = path.suffix == ".jsonl"
    source_records = (
        [line for line in text.replace("\r\n", "\n").split("\n") if line.strip()]
        if is_jsonl
        else [text]
    )
    records: list[object] = []
    for source in source_records:
        pointer = _pointer((str(len(records)),)) if is_jsonl else ""
        try:
            record = _loads(source)
        except RecursionError as exc:
            raise _ReadFailure(
                _finding(
                    FINDING_ARTIFACT_UNREADABLE,
                    artifact,
                    pointer,
                    "JSON nesting exceeds supported depth",
                )
            ) from exc
        except ValueError as exc:
            if "recursion depth" in str(exc).lower():
                raise _ReadFailure(
                    _finding(
                        FINDING_ARTIFACT_UNREADABLE,
                        artifact,
                        pointer,
                        "JSON nesting exceeds supported depth",
                    )
                ) from exc
            raise _ReadFailure(
                _finding(FINDING_ARTIFACT_UNREADABLE, artifact, "", "invalid JSON")
            ) from exc
        if not _within_json_nesting_limit(record):
            raise _ReadFailure(
                _finding(
                    FINDING_ARTIFACT_UNREADABLE,
                    artifact,
                    pointer,
                    "JSON nesting exceeds supported depth",
                )
            )
        records.append(record)
    return records


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_json(value: object) -> str:
    # JSON escapes can decode to lone surrogates. Escape only those code
    # points so all previously encodable inputs retain their exact digests.
    data = _canonical(value).encode("utf-8", errors="backslashreplace")
    return hashlib.sha256(data).hexdigest()


def _volatile_rule(artifact: str, path: tuple[str, ...]) -> str | None:
    if not path:
        return None
    key = path[-1]
    if key in WALL_CLOCK_KEYS:
        return VOLATILE_RULE_WALL_CLOCK
    if key in MEASURED_DURATION_KEYS:
        return VOLATILE_RULE_MEASURED_DURATION
    if key == "run_id":
        return VOLATILE_RULE_RUN_ID
    if (
        artifact == "manifest.json"
        and len(path) == 5
        and path[1:3] == ("runtime", "artifacts")
        and key in {"sha256", "bytes"}
    ):
        return VOLATILE_RULE_MANIFEST_ARTIFACT_DIGEST
    return None


def project_volatile(
    value: object,
    *,
    artifact: str,
    counts: dict[str, int] | None = None,
    _path: tuple[str, ...] = (),
) -> object:
    """Return a copy of ``value`` with volatile fields removed.

    ``_path`` starts with the record index so manifest rules can be anchored.
    Removed fields are tallied by rule into ``counts`` when given.
    """
    if isinstance(value, Mapping):
        projected: dict[str, object] = {}
        for key in sorted(value):
            child_path = (*_path, str(key))
            rule = _volatile_rule(artifact, child_path)
            if rule is not None:
                if counts is not None:
                    counts[rule] = counts.get(rule, 0) + 1
                continue
            projected[str(key)] = project_volatile(
                value[key], artifact=artifact, counts=counts, _path=child_path
            )
        return projected
    if isinstance(value, list):
        return [
            project_volatile(item, artifact=artifact, counts=counts, _path=(*_path, str(i)))
            for i, item in enumerate(value)
        ]
    return value


def _pointer(path: tuple[str, ...]) -> str:
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in path)


def _drift_code(path: tuple[str, ...]) -> str:
    keys = [part for part in path if not part.isdigit()]
    if keys and keys[-1] in ENVIRONMENT_KEYS:
        return FINDING_ENVIRONMENT_DRIFT
    if "log_dir_metadata" in keys:
        return FINDING_ENVIRONMENT_DRIFT
    if any(key in IDENTITY_KEYS for key in keys):
        return FINDING_IDENTITY_DRIFT
    return FINDING_CONTENT_DRIFT


def _malformed_container(artifact: str, path: tuple[str, ...], value: object) -> bool:
    """Keep arbitrary keys inside malformed evidence out of finding paths."""
    if len(path) == 1 and artifact in {
        "history.jsonl", "prompt_history.jsonl", "archive_events.jsonl"
    }:
        return not isinstance(value, Mapping)
    if artifact == "history.jsonl":
        if path[1:] == ("metadata",):
            return not isinstance(value, Mapping)
        if path[1:] in {("id",), ("parent_id",), ("metadata", "prompt_program_id")}:
            return isinstance(value, (Mapping, list))
    if artifact == "prompt_history.jsonl" and path[1:] == ("program", "id"):
        return isinstance(value, (Mapping, list))
    return False


def _diff(
    artifact: str,
    left: object,
    right: object,
    path: tuple[str, ...],
    out: list[tuple[tuple[str, ...], str]],
) -> None:
    if _malformed_container(artifact, path, left) or _malformed_container(artifact, path, right):
        if _canonical(left) != _canonical(right):
            out.append((path, "value differs"))
        return
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        for key in sorted(set(left) | set(right)):
            child = (*path, key)
            if key not in left:
                out.append((child, "missing in left run"))
            elif key not in right:
                out.append((child, "missing in right run"))
            else:
                _diff(artifact, left[key], right[key], child, out)
        return
    if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        for index, (a, b) in enumerate(zip(left, right)):
            _diff(artifact, a, b, (*path, str(index)), out)
        return
    if type(left) is not type(right) or left != right:
        if isinstance(left, list) and isinstance(right, list):
            out.append((path, f"list length {len(left)} != {len(right)}"))
        else:
            out.append((path, "value differs"))


def _artifact_names(run_dir: Path) -> set[str]:
    names: set[str] = set()
    for path in run_dir.rglob("*"):
        rel = path.relative_to(run_dir)
        if any(part.startswith(".") for part in rel.parts):
            continue  # lock files and other hidden helpers carry no run content
        if path.is_file() or is_path_link(path):
            names.add(rel.as_posix())
    return names


def _compare_artifact(
    left_dir: Path,
    right_dir: Path,
    artifact: str,
    counts: dict[str, int],
    max_bytes: int,
) -> list[ReplayFinding]:
    left_path = left_dir / artifact
    right_path = right_dir / artifact
    suffix = Path(artifact).suffix
    try:
        if suffix in {".json", ".jsonl"}:
            left_records = _read_records(left_path, artifact, max_bytes)
            right_records = _read_records(right_path, artifact, max_bytes)
        else:
            left_raw = _read_bytes(left_path, artifact, max_bytes)
            right_raw = _read_bytes(right_path, artifact, max_bytes)
            if left_raw != right_raw:
                return [_finding(FINDING_BYTES_DRIFT, artifact, "", "bytes differ")]
            return []
    except _ReadFailure as failure:
        return [failure.finding]
    findings: list[ReplayFinding] = []
    if len(left_records) != len(right_records):
        findings.append(
            _finding(
                FINDING_RECORD_COUNT_DRIFT,
                artifact,
                "",
                f"{len(left_records)} != {len(right_records)} records",
            )
        )
    left_projected = [
        project_volatile(r, artifact=artifact, counts=counts, _path=(str(i),))
        for i, r in enumerate(left_records)
    ]
    right_projected = [
        project_volatile(r, artifact=artifact, _path=(str(i),))
        for i, r in enumerate(right_records)
    ]
    differences: list[tuple[tuple[str, ...], str]] = []
    for index, (a, b) in enumerate(zip(left_projected, right_projected)):
        _diff(artifact, a, b, (str(index),), differences)
    for path, detail in differences[:_MAX_FINDINGS_PER_ARTIFACT]:
        findings.append(_finding(_drift_code(path), artifact, _pointer(path), detail))
    if len(differences) > _MAX_FINDINGS_PER_ARTIFACT:
        findings.append(
            _finding(
                FINDING_CONTENT_DRIFT,
                artifact,
                "",
                f"{len(differences) - _MAX_FINDINGS_PER_ARTIFACT} more differences not listed",
            )
        )
    return findings


def _optional_records(
    run_dir: Path, artifact: str, findings: list[ReplayFinding], max_bytes: int
) -> list[object]:
    path = run_dir / artifact
    if not path.exists() and not is_path_link(path):
        return []
    try:
        records = _read_records(path, artifact, max_bytes)
    except _ReadFailure as failure:
        findings.append(failure.finding)
        return []
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            findings.append(
                _finding(FINDING_ARTIFACT_UNREADABLE, artifact, _pointer((str(index),)),
                         "record must be an object")
            )
    return records


def _scheme_findings(
    artifact: str,
    pointer: str,
    scheme: str,
    legacy: str,
    opaque: str,
) -> list[ReplayFinding]:
    if scheme == legacy:
        return [_finding(FINDING_LEGACY_UUID4_ID, artifact, pointer, "readable legacy id")]
    if scheme == opaque:
        return [_finding(FINDING_OPAQUE_ID, artifact, pointer, "id is not content-addressed")]
    return []


def audit_run_identifiers(
    run_dir: str | Path,
    *,
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> RunIdentifierAudit:
    """Classify the program and prompt ids of one saved run, read-only."""
    root = Path(run_dir)
    findings: list[ReplayFinding] = []
    history = _optional_records(root, "history.jsonl", findings, max_artifact_bytes)
    prompts = _optional_records(root, "prompt_history.jsonl", findings, max_artifact_bytes)
    archive = _optional_records(root, "archive_events.jsonl", findings, max_artifact_bytes)

    program_schemes: dict[str, int] = {}
    program_ids: list[object] = []
    lineage: list[list[object]] = []
    seen: set[str] = set()
    for index, row in enumerate(history):
        if not isinstance(row, Mapping):
            continue
        program_id = row.get("id")
        scheme = program_id_scheme(program_id)
        program_schemes[scheme] = program_schemes.get(scheme, 0) + 1
        pointer = _pointer((str(index), "id"))
        findings.extend(
            _scheme_findings(
                "history.jsonl",
                pointer,
                scheme,
                PROGRAM_ID_SCHEME_LEGACY_UUID4,
                PROGRAM_ID_SCHEME_OPAQUE,
            )
        )
        if isinstance(program_id, str):
            if program_id in seen:
                findings.append(
                    _finding(FINDING_DUPLICATE_PROGRAM_ID, "history.jsonl", pointer)
                )
            seen.add(program_id)
        program_ids.append(program_id)
        lineage.append([program_id, row.get("parent_id")])

    for index, row in enumerate(history):
        if not isinstance(row, Mapping):
            continue
        parent_id = row.get("parent_id")
        if parent_id is not None and not isinstance(parent_id, str):
            findings.append(
                _finding(FINDING_ARTIFACT_UNREADABLE, "history.jsonl",
                         _pointer((str(index), "parent_id")), "reference must be a string or null")
            )
        elif parent_id is not None and parent_id not in seen:
            findings.append(
                _finding(
                    FINDING_UNKNOWN_PARENT_ID,
                    "history.jsonl",
                    _pointer((str(index), "parent_id")),
                    "parent is not in history",
                )
            )

    prompt_schemes: dict[str, int] = {}
    prompt_ids: list[object] = []
    prompt_seen: set[str] = set()
    for index, row in enumerate(prompts):
        if not isinstance(row, Mapping):
            continue
        program = row.get("program")
        if row.get("event") != "add" or not isinstance(program, Mapping):
            continue
        prompt_id = program.get("id")
        scheme = prompt_id_scheme(prompt_id)
        prompt_schemes[scheme] = prompt_schemes.get(scheme, 0) + 1
        findings.extend(
            _scheme_findings(
                "prompt_history.jsonl",
                _pointer((str(index), "program", "id")),
                scheme,
                PROMPT_ID_SCHEME_LEGACY_UUID4,
                PROMPT_ID_SCHEME_OPAQUE,
            )
        )
        prompt_ids.append(prompt_id)
        if isinstance(prompt_id, str):
            prompt_seen.add(prompt_id)

    for index, row in enumerate(history):
        if not isinstance(row, Mapping):
            continue
        metadata = row.get("metadata", {})
        if not isinstance(metadata, Mapping):
            findings.append(
                _finding(FINDING_ARTIFACT_UNREADABLE, "history.jsonl",
                         _pointer((str(index), "metadata")), "metadata must be an object")
            )
            continue
        prompt_id = metadata.get("prompt_program_id")
        pointer = _pointer((str(index), "metadata", "prompt_program_id"))
        if prompt_id is not None and not isinstance(prompt_id, str):
            findings.append(
                _finding(FINDING_ARTIFACT_UNREADABLE, "history.jsonl", pointer,
                         "reference must be a string or null")
            )
        elif prompts and prompt_id is not None and prompt_id not in prompt_seen:
            findings.append(
                _finding(
                    FINDING_UNKNOWN_PROMPT_ID,
                    "history.jsonl",
                    pointer,
                    "prompt is not in prompt history",
                )
            )

    archive_projected = [
        project_volatile(row, artifact="archive_events.jsonl", _path=(str(i),))
        for i, row in enumerate(archive)
        if isinstance(row, Mapping)
    ]
    digests = ReplayDigests(
        program_ids=_sha256_json(program_ids),
        lineage=_sha256_json(lineage),
        prompt_ids=_sha256_json(prompt_ids),
        archive_events=_sha256_json(archive_projected),
    )
    return RunIdentifierAudit(
        program_id_schemes=program_schemes,
        prompt_id_schemes=prompt_schemes,
        digests=digests,
        findings=_sorted_findings(findings),
    )


def audit_replay_pair(
    left_run_dir: str | Path,
    right_run_dir: str | Path,
    *,
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> ReplayAuditReport:
    """Compare two saved runs that should replay identically, read-only."""
    if isinstance(max_artifact_bytes, bool) or not isinstance(max_artifact_bytes, int):
        raise ValueError("max_artifact_bytes must be a positive integer")
    if max_artifact_bytes <= 0:
        raise ValueError("max_artifact_bytes must be a positive integer")
    left_dir = Path(left_run_dir)
    right_dir = Path(right_run_dir)
    for label, directory in (("left", left_dir), ("right", right_dir)):
        if is_path_link(directory) or not directory.is_dir():
            raise ValueError(f"{label} run directory must be an existing, unlinked directory")
    left_names = _artifact_names(left_dir)
    right_names = _artifact_names(right_dir)
    findings: list[ReplayFinding] = []
    for name in sorted(left_names - right_names):
        findings.append(_finding(FINDING_ARTIFACT_MISSING, name, "", "missing in right run"))
    for name in sorted(right_names - left_names):
        findings.append(_finding(FINDING_ARTIFACT_MISSING, name, "", "missing in left run"))
    counts: dict[str, int] = {}
    shared = tuple(sorted(left_names & right_names))
    for name in shared:
        findings.extend(_compare_artifact(left_dir, right_dir, name, counts, max_artifact_bytes))

    left = audit_run_identifiers(left_dir, max_artifact_bytes=max_artifact_bytes)
    right = audit_run_identifiers(right_dir, max_artifact_bytes=max_artifact_bytes)
    left_digests = left.digests.to_record()
    right_digests = right.digests.to_record()
    for name in sorted(left_digests):
        if left_digests[name] != right_digests[name]:
            findings.append(
                _finding(FINDING_DIGEST_MISMATCH, "run", f"/digests/{name}", "digests differ")
            )
    return ReplayAuditReport(
        artifacts_compared=shared,
        ignored_volatile=counts,
        left=left,
        right=right,
        findings=_sorted_findings(findings),
    )
