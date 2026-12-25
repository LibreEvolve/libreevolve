"""Validate and render the AlphaEvolve source-claim parity matrix offline.

The matrix (``docs/program/alphaevolve-recreation/parity-matrix.json``) maps
each capability the AlphaEvolve paper (arXiv:2506.13131) describes to
LibreEvolve's status, the code and tests that back it, the independent
verifier records that checked it, and its known gaps. This module only reads
committed files: it never runs tests, contacts a provider or opens a network
connection.

Rules enforced by :func:`validate_matrix`:

* every referenced code path, test file and ``file::name`` test node exists;
* every verifier record is a committed local file whose SHA-256 (of its
  LF-normalized bytes) matches the pin in the matrix, and whose content is a
  well-formed ``libreevolve.parity_verifier_record.v1`` record;
* a claim marked ``implemented`` names code, at least one test and at least
  one passing verifier record; ``partial`` and ``not_implemented`` claims name
  at least one gap;
* a claim is reported as ``verified`` only when a referenced record passed;
  everything else is rendered ``unverified``;
* text fields carry no absolute paths, e-mail addresses or private hosts.

:func:`render_markdown` produces the committed Markdown table; ``--check``
fails when that file is stale.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

MATRIX_SCHEMA = "libreevolve.parity_matrix.v1"
RECORD_SCHEMA = "libreevolve.parity_verifier_record.v1"
MATRIX_PATH = "docs/program/alphaevolve-recreation/parity-matrix.json"
MARKDOWN_PATH = "docs/program/alphaevolve-recreation/parity-matrix.md"

STATUSES = ("implemented", "partial", "not_implemented")
OUTCOMES = ("passed", "passed_with_gaps", "failed")
PASSING_OUTCOMES = frozenset({"passed", "passed_with_gaps"})

_MATRIX_KEYS = frozenset({"schema", "title", "source", "notice", "claims", "verifier_records"})
_SOURCE_KEYS = frozenset({"citation", "arxiv", "record"})
_CLAIM_KEYS = frozenset(
    {"id", "capability", "source_section", "status", "summary", "code", "tests", "verifier_records", "gaps"}
)
_RECORD_REF_KEYS = frozenset({"id", "path", "sha256"})
_RECORD_KEYS = frozenset(
    {"schema", "id", "kind", "subject_pr", "merge_commit", "checked_heads", "scope", "checks", "outcome", "does_not_show"}
)
_RECORD_KINDS = frozenset({"independent_check", "installed_wheel_check"})

_CLAIM_ID = re.compile(r"^AE-C\d{2}$")
_RECORD_ID = re.compile(r"^AE-V\d{2}$")
_PIN = re.compile(r"^sha256:[0-9a-f]{64}$")
_FULL_COMMIT = re.compile(r"^git:[0-9a-f]{40}$")
_SHORT_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Text that must never appear in the public matrix or its records.
_FORBIDDEN_TEXT = (
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "an e-mail address"),
    (re.compile(r"(^|[\s(\"'`])/(home|Users|root|tmp|var|private|etc|mnt|opt)/"), "an absolute POSIX path"),
    (re.compile(r"\b[A-Za-z]:[\\/]"), "an absolute Windows path"),
    (re.compile(r"\\\\[A-Za-z0-9]"), "a UNC path"),
    (re.compile(r"\b[a-z0-9-]+\.(internal|local|lan|corp)\b", re.IGNORECASE), "a private host name"),
    (re.compile(r"\b(sk-[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{12,})"), "a credential-shaped token"),
)


class ParityMatrixError(ValueError):
    """Raised when the matrix or a verifier record breaks a rule."""


@dataclass(frozen=True)
class ClaimView:
    """A validated claim with its derived verification state."""

    id: str
    capability: str
    source_section: str
    status: str
    summary: str
    code: tuple[str, ...]
    tests: tuple[str, ...]
    verifier_records: tuple[str, ...]
    gaps: tuple[str, ...]
    verified: bool


@dataclass(frozen=True)
class RecordView:
    """A hash-verified verifier record."""

    id: str
    path: str
    kind: str
    subject_pr: int
    merge_commit: str
    outcome: str
    scope: str


@dataclass(frozen=True)
class MatrixView:
    """The validated matrix, ready to render."""

    title: str
    citation: str
    arxiv: str
    source_record: str
    notice: str
    claims: tuple[ClaimView, ...]
    records: tuple[RecordView, ...]


def lf_sha256(data: bytes) -> str:
    """Return the SHA-256 of ``data`` with CRLF and CR normalized to LF.

    Windows checkouts may convert text to CRLF; hashing LF-normalized bytes
    keeps the pin stable across platforms without hiding content edits.
    """

    return hashlib.sha256(data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")).hexdigest()


def pin(data: bytes) -> str:
    """Return the ``sha256:<hex>`` pin the matrix stores for a record file.

    The prefix keeps pins self-describing (and out of the high-entropy secret
    scanner's bare-hex pattern).
    """

    return f"sha256:{lf_sha256(data)}"


def _fail(message: str) -> None:
    raise ParityMatrixError(message)


def _exact_keys(value: Any, keys: frozenset[str], label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{label} must be an object")
    missing = sorted(keys - set(value))
    extra = sorted(set(value) - keys)
    if missing or extra:
        _fail(f"{label} keys differ: missing={missing} unexpected={extra}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        _fail(f"{label} must be a nonempty string without surrounding whitespace")
    for pattern, what in _FORBIDDEN_TEXT:
        if pattern.search(value):
            _fail(f"{label} contains {what}")
    return value


def _text_list(value: Any, label: str, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list):
        _fail(f"{label} must be a list")
    items = tuple(_text(item, f"{label}[{index}]") for index, item in enumerate(value))
    if not allow_empty and not items:
        _fail(f"{label} must not be empty")
    if len(set(items)) != len(items):
        _fail(f"{label} contains duplicates")
    return items


def _relative_path(value: str, label: str) -> PurePosixPath:
    path = PurePosixPath(value)
    segments = value.split("/")
    if (
        "\\" in value
        or path.is_absolute()
        or any(segment in ("", ".", "..") for segment in segments)
    ):
        _fail(f"{label} must be a relative POSIX path inside the repository: {value!r}")
    return path


def _existing(root: Path, value: str, label: str) -> Path:
    relative = _relative_path(value, label)
    target = root.joinpath(*relative.parts)
    if not target.exists():
        _fail(f"{label} does not exist: {value}")
    return target


def _defined_names(source: str, filename: str) -> dict[str, set[str]]:
    """Map top-level test functions and classes to their method names."""

    tree = ast.parse(source, filename=filename)
    names: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names[node.name] = set()
        elif isinstance(node, ast.ClassDef):
            names[node.name] = {
                child.name for child in node.body if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    return names


def _check_test_ref(root: Path, ref: str, label: str, cache: dict[str, dict[str, set[str]]]) -> None:
    file_part, _, node = ref.partition("::")
    relative = _relative_path(file_part, label)
    if relative.parts[0] != "tests" or relative.suffix != ".py" or not relative.name.startswith("test_"):
        _fail(f"{label} must name a tests/**/test_*.py file: {ref}")
    target = _existing(root, file_part, label)
    if not node:
        return
    if file_part not in cache:
        cache[file_part] = _defined_names(target.read_text(encoding="utf-8"), file_part)
    names = cache[file_part]
    parts = node.split("::")
    if len(parts) > 2 or not all(_IDENT.match(part) for part in parts):
        _fail(f"{label} has a malformed test node: {ref}")
    if parts[0] not in names:
        _fail(f"{label} names a test that is not defined: {ref}")
    if len(parts) == 2 and parts[1] not in names[parts[0]]:
        _fail(f"{label} names a method that is not defined: {ref}")


def validate_record(data: Any, *, expected_id: str, label: str) -> RecordView:
    """Validate one verifier record's content."""

    record = _exact_keys(data, _RECORD_KEYS, label)
    if record["schema"] != RECORD_SCHEMA:
        _fail(f"{label} schema must be {RECORD_SCHEMA}")
    if record["id"] != expected_id:
        _fail(f"{label} id {record['id']!r} does not match {expected_id!r}")
    kind = _text(record["kind"], f"{label}.kind")
    if kind not in _RECORD_KINDS:
        _fail(f"{label}.kind must be one of {sorted(_RECORD_KINDS)}")
    subject_pr = record["subject_pr"]
    if isinstance(subject_pr, bool) or not isinstance(subject_pr, int) or subject_pr <= 0:
        _fail(f"{label}.subject_pr must be a positive integer")
    merge_commit = record["merge_commit"]
    if not isinstance(merge_commit, str) or not _FULL_COMMIT.match(merge_commit):
        _fail(f"{label}.merge_commit must be 'git:' plus a full 40-hex commit id")
    heads = record["checked_heads"]
    if not isinstance(heads, list) or not heads:
        _fail(f"{label}.checked_heads must be a nonempty list")
    for index, head in enumerate(heads):
        if not isinstance(head, str) or not _SHORT_COMMIT.match(head):
            _fail(f"{label}.checked_heads[{index}] must be a 7-40 hex commit id")
    outcome = record["outcome"]
    if outcome not in OUTCOMES:
        _fail(f"{label}.outcome must be one of {list(OUTCOMES)}")
    scope = _text(record["scope"], f"{label}.scope")
    _text_list(record["checks"], f"{label}.checks", allow_empty=False)
    _text_list(record["does_not_show"], f"{label}.does_not_show", allow_empty=False)
    return RecordView(
        id=expected_id,
        path="",
        kind=kind,
        subject_pr=subject_pr,
        merge_commit=merge_commit.removeprefix("git:"),
        outcome=outcome,
        scope=scope,
    )


def _validate_records(root: Path, refs: Any) -> dict[str, RecordView]:
    if not isinstance(refs, list) or not refs:
        _fail("verifier_records must be a nonempty list")
    records: dict[str, RecordView] = {}
    paths: set[str] = set()
    for index, raw in enumerate(refs):
        label = f"verifier_records[{index}]"
        ref = _exact_keys(raw, _RECORD_REF_KEYS, label)
        record_id = ref["id"]
        if not isinstance(record_id, str) or not _RECORD_ID.match(record_id):
            _fail(f"{label}.id must match AE-Vnn")
        if record_id in records:
            _fail(f"duplicate verifier record id {record_id}")
        path_text = _text(ref["path"], f"{label}.path")
        if path_text in paths:
            _fail(f"duplicate verifier record path {path_text}")
        paths.add(path_text)
        pinned = ref["sha256"]
        if not isinstance(pinned, str) or not _PIN.match(pinned):
            _fail(f"{label}.sha256 must be 'sha256:' plus 64 lowercase hex digits")
        target = _existing(root, path_text, f"{label}.path")
        if not target.is_file():
            _fail(f"{label}.path must be a file: {path_text}")
        data = target.read_bytes()
        actual = pin(data)
        if actual != pinned:
            _fail(f"{record_id} hash mismatch: pinned {pinned}, file has {actual}")
        try:
            content = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            _fail(f"{record_id} is not valid UTF-8 JSON: {exc}")
        view = validate_record(content, expected_id=record_id, label=record_id)
        records[record_id] = RecordView(**{**view.__dict__, "path": path_text})
    return records


def _validate_claim(
    root: Path,
    raw: Any,
    index: int,
    records: Mapping[str, RecordView],
    cache: dict[str, dict[str, set[str]]],
) -> ClaimView:
    label = f"claims[{index}]"
    claim = _exact_keys(raw, _CLAIM_KEYS, label)
    claim_id = claim["id"]
    if not isinstance(claim_id, str) or not _CLAIM_ID.match(claim_id):
        _fail(f"{label}.id must match AE-Cnn")
    label = claim_id
    status = claim["status"]
    if status not in STATUSES:
        _fail(f"{label}.status must be one of {list(STATUSES)}")
    code = _text_list(claim["code"], f"{label}.code", allow_empty=True)
    for path in code:
        _existing(root, path, f"{label}.code")
    tests = _text_list(claim["tests"], f"{label}.tests", allow_empty=True)
    for ref in tests:
        _check_test_ref(root, ref, f"{label}.tests", cache)
    record_ids = _text_list(claim["verifier_records"], f"{label}.verifier_records", allow_empty=True)
    for record_id in record_ids:
        if record_id not in records:
            _fail(f"{label} references unknown verifier record {record_id}")
    gaps = _text_list(claim["gaps"], f"{label}.gaps", allow_empty=True)
    verified = any(records[record_id].outcome in PASSING_OUTCOMES for record_id in record_ids)
    if status == "implemented":
        if not code or not tests:
            _fail(f"{label} is implemented but lacks code or test evidence")
        if not verified:
            _fail(f"{label} is implemented but has no passing independent verifier record")
    else:
        if not gaps:
            _fail(f"{label} is {status} but lists no known gap")
    if status == "not_implemented" and verified:
        _fail(f"{label} is not_implemented but cites a passing verifier record")
    return ClaimView(
        id=claim_id,
        capability=_text(claim["capability"], f"{label}.capability"),
        source_section=_text(claim["source_section"], f"{label}.source_section"),
        status=status,
        summary=_text(claim["summary"], f"{label}.summary"),
        code=code,
        tests=tests,
        verifier_records=record_ids,
        gaps=gaps,
        verified=verified,
    )


def validate_matrix(data: Any, root: Path) -> MatrixView:
    """Validate a parsed matrix against the repository at ``root``."""

    matrix = _exact_keys(data, _MATRIX_KEYS, "matrix")
    if matrix["schema"] != MATRIX_SCHEMA:
        _fail(f"matrix schema must be {MATRIX_SCHEMA}")
    source = _exact_keys(matrix["source"], _SOURCE_KEYS, "source")
    source_record = _text(source["record"], "source.record")
    _existing(root, source_record, "source.record")
    records = _validate_records(root, matrix["verifier_records"])
    raw_claims = matrix["claims"]
    if not isinstance(raw_claims, list) or not raw_claims:
        _fail("claims must be a nonempty list")
    cache: dict[str, dict[str, set[str]]] = {}
    claims = tuple(_validate_claim(root, raw, index, records, cache) for index, raw in enumerate(raw_claims))
    ids = [claim.id for claim in claims]
    if len(set(ids)) != len(ids):
        _fail("duplicate claim id")
    if ids != sorted(ids):
        _fail("claims must be sorted by id")
    used = {record_id for claim in claims for record_id in claim.verifier_records}
    unused = sorted(set(records) - used)
    if unused:
        _fail(f"verifier records not cited by any claim: {unused}")
    return MatrixView(
        title=_text(matrix["title"], "title"),
        citation=_text(source["citation"], "source.citation"),
        arxiv=_text(source["arxiv"], "source.arxiv"),
        source_record=source_record,
        notice=_text(matrix["notice"], "notice"),
        claims=claims,
        records=tuple(records[key] for key in sorted(records)),
    )


def load_matrix(root: Path, matrix_path: str = MATRIX_PATH) -> MatrixView:
    """Read and validate the committed matrix."""

    target = _existing(root, matrix_path, "matrix path")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        _fail(f"{matrix_path} is not valid JSON: {exc}")
    return validate_matrix(data, root)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _code_list(items: Iterable[str]) -> str:
    return ", ".join(f"`{_cell(item)}`" for item in items) or "none"


def _link_from_markdown(path: str) -> str:
    """Return ``path`` relative to the rendered Markdown file's directory."""

    depth = len(PurePosixPath(MARKDOWN_PATH).parent.parts)
    return "../" * depth + path


def render_markdown(view: MatrixView) -> str:
    """Render the matrix as deterministic Markdown with LF line endings."""

    counts = {status: sum(1 for claim in view.claims if claim.status == status) for status in STATUSES}
    verified = sum(1 for claim in view.claims if claim.verified)
    lines: list[str] = [
        f"# {view.title}",
        "",
        "<!-- Generated by `python -m libreevolve.tools.parity_matrix --write`; do not edit by hand. -->",
        "",
        f"Source: {view.citation} (arXiv:{view.arxiv}); see the "
        f"[source record]({_link_from_markdown(view.source_record)}).",
        "",
        view.notice,
        "",
        f"Claims: {len(view.claims)} — implemented {counts['implemented']}, partial {counts['partial']}, "
        f"not implemented {counts['not_implemented']}; independently verified {verified}, "
        f"unverified {len(view.claims) - verified}.",
        "",
        "A claim is **verified** only when it cites a hash-pinned verifier record whose outcome passed. "
        "`implemented` requires code, tests and such a record.",
        "",
        "| ID | Capability | Source | Status | Verification | Tests | Known gaps |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for claim in view.claims:
        verification = "verified (" + ", ".join(claim.verifier_records) + ")" if claim.verified else "unverified"
        lines.append(
            "| "
            + " | ".join(
                [
                    claim.id,
                    _cell(claim.capability),
                    _cell(claim.source_section),
                    claim.status.replace("_", " "),
                    verification,
                    str(len(claim.tests)),
                    str(len(claim.gaps)),
                ]
            )
            + " |"
        )
    lines += ["", "## Claims", ""]
    for claim in view.claims:
        lines += [
            f"### {claim.id}: {claim.capability}",
            "",
            f"- Status: **{claim.status.replace('_', ' ')}**; "
            f"{'verified' if claim.verified else 'unverified'}.",
            f"- Source: {claim.source_section}.",
            f"- LibreEvolve: {claim.summary}",
            f"- Code: {_code_list(claim.code)}.",
            f"- Tests: {_code_list(claim.tests)}.",
            f"- Verifier records: {', '.join(claim.verifier_records) or 'none'}.",
        ]
        if claim.gaps:
            lines.append("- Known gaps:")
            lines += [f"  - {gap}" for gap in claim.gaps]
        lines.append("")
    lines += [
        "## Verifier records",
        "",
        "Each record is a committed JSON file pinned by the SHA-256 of its LF-normalized bytes.",
        "",
        "| ID | Kind | PR | Merge commit | Outcome | Scope |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for record in view.records:
        lines.append(
            f"| [{record.id}]({_link_from_markdown(record.path)}) | {record.kind.replace('_', ' ')} | "
            f"#{record.subject_pr} | `{record.merge_commit[:12]}` | {record.outcome.replace('_', ' ')} | "
            f"{_cell(record.scope)} |"
        )
    lines.append("")
    return "\n".join(lines)


def check_rendered(root: Path, view: MatrixView, markdown_path: str = MARKDOWN_PATH) -> None:
    """Fail when the committed Markdown differs from a fresh render."""

    target = root.joinpath(*_relative_path(markdown_path, "markdown path").parts)
    expected = render_markdown(view)
    if not target.is_file():
        _fail(f"{markdown_path} is missing; run with --write")
    actual = target.read_bytes().replace(b"\r\n", b"\n").decode("utf-8")
    if actual != expected:
        _fail(f"{markdown_path} is stale; run `python -m libreevolve.tools.parity_matrix --write`")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root (default: cwd)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate and fail if the Markdown is stale (default)")
    mode.add_argument("--write", action="store_true", help="validate and rewrite the Markdown")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        view = load_matrix(root)
        if args.write:
            target = root.joinpath(*PurePosixPath(MARKDOWN_PATH).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(render_markdown(view).encode("utf-8"))
        else:
            check_rendered(root, view)
    except ParityMatrixError as exc:
        print(f"parity matrix: {exc}", file=sys.stderr)
        return 1
    print(f"parity matrix: {len(view.claims)} claims, {len(view.records)} verifier records OK")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
