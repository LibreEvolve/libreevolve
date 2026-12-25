"""Sanitized matrix-rank table exhibits (#829).

Ported from ``libreevolve-experimental``
(``libreevolve/problems/benchmarks/matrix_exhibits.py``) and narrowed to what
``main`` can check offline: the AlphaEvolve Appendix A Table 3 matrix-rank
table (arXiv:2506.13131v1), rebuilt row by row from the committed audit in
:mod:`.appendix_a_audit`.

Left out of this port on purpose: the experimental Table 2 selection (the
selection list is not on ``main``), and the Figure 4 / Figure 9 exhibits,
which embed PDF excerpts, OCR text and rendered page images. Exhibits here
carry only numeric facts and short captions written for this repository; no
paper text is reproduced.

Sanitized means: every string in the exhibit is free of absolute or
home-relative filesystem paths, ``file:`` URLs, URLs to hosts outside
:data:`ALLOWED_URL_HOSTS`, and forbidden keys such as excerpts, OCR text,
credentials, host or runner names (:func:`sanitization_issues`).

Honesty boundary: each row repeats the audit's ``libreevolve_status``
(``certified``, ``claimed_only`` or ``not_attempted``) and the validator
refuses any other value, so an exhibit cannot upgrade a paper claim into a
LibreEvolve result. Rendered table files are optional; until a file is
emitted and verified by digest its status is ``not_emitted`` (contract only).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Mapping

from . import appendix_a_audit
from ._evidence import ID_RE
from .matrix_artifact_identity import matrix_artifact_inventory_record
from .matrix_results import (
    APPENDIX_A_TARGET_SUITE,
    appendix_a_target_records,
    paper_complex_target_ids,
)

MATRIX_RANK_TABLE_EXHIBIT_SCHEMA = "libreevolve.alphaevolve_matrix_rank_table_exhibit.v1"
SOURCE_PAPER_ID = "2506.13131v1"
TABLE_ID = "appendix_a_table3_matrix_rank_full"
SOURCE_TABLE = "Appendix A, Table 3"
OUTCOME_ENCODING = {
    "matched": "neutral",
    "surpassed": "green",
    "fell_behind": "red",
}
EXPECTED_OUTCOME_COUNTS = {
    "matched": appendix_a_audit.EXPECTED_COMPARISON_COUNTS["matches"],
    "surpassed": appendix_a_audit.EXPECTED_COMPARISON_COUNTS["improves"],
    "fell_behind": appendix_a_audit.EXPECTED_COMPARISON_COUNTS["behind"],
}
RENDERED_ARTIFACT_KEYS = ("rendered_table", "plain_text_table")
RENDERED_ARTIFACT_STATUSES = ("not_emitted", "emitted")
ALLOWED_URL_HOSTS = frozenset({"arxiv.org", "doi.org", "github.com"})
FORBIDDEN_KEYS = frozenset(
    {
        "source_pdf_excerpt",
        "paper_text_excerpt",
        "ocr_text",
        "api_key",
        "token",
        "password",
        "secret",
        "credentials",
        "hostname",
        "host",
        "runner",
        "username",
    }
)
MAX_STRING_LENGTH = 1024
CLAIM_BOUNDARY = (
    "Numeric facts transcribed from Appendix A Table 3 with the LibreEvolve audit "
    "status of each row. Only rows marked certified have a committed witness that "
    "passed exact verification; the others are paper claims not reproduced here."
)

_ROW_FIELDS = (
    "target_id",
    "row_order",
    "dimensions",
    "field",
    "best_known_rank",
    "alphaevolve_rank",
    "outcome",
    "complex_valued",
    "libreevolve_status",
)
_URL_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):(//)?([^/\s?#]*)")
_WINDOWS_ABS_RE = re.compile(r"(?:^|[\s\"'(=])[A-Za-z]:[\\/]")
_POSIX_ABS_RE = re.compile(r"(?:^|[\s\"'(=])(?:/(?:home|Users|root|tmp|var|etc|mnt|private|opt)\b|~[/\\])")


@dataclass(frozen=True)
class MatrixExhibitIssue:
    code: str
    message: str


@dataclass(frozen=True)
class MatrixRankTableExhibitValidation:
    ok: bool
    row_count: int
    certified_row_count: int
    emitted_artifact_count: int
    issues: tuple[MatrixExhibitIssue, ...]


def matrix_rank_table_exhibit_record() -> dict[str, Any]:
    """Build the sanitized Appendix A Table 3 exhibit from the audit."""

    targets = appendix_a_target_records()
    counts = {key: 0 for key in OUTCOME_ENCODING}
    rows = []
    for index, target in enumerate(targets, 1):
        counts[target["outcome"]] += 1
        rows.append(
            {
                "target_id": target["id"],
                "row_order": index,
                "dimensions": target["dimensions"],
                "field": target["field"],
                "best_known_rank": target["best_known_rank"],
                "alphaevolve_rank": target["alphaevolve_rank"],
                "outcome": target["outcome"],
                "complex_valued": target["complex_valued"],
                "libreevolve_status": target["libreevolve_status"],
            }
        )
    return {
        "schema": MATRIX_RANK_TABLE_EXHIBIT_SCHEMA,
        "source_paper_id": SOURCE_PAPER_ID,
        "source_table": SOURCE_TABLE,
        "target_suite": APPENDIX_A_TARGET_SUITE,
        "table_id": TABLE_ID,
        "audit_schema": appendix_a_audit.AUDIT_SCHEMA,
        "audit_version": appendix_a_audit.AUDIT_VERSION,
        "row_count": len(rows),
        "outcome_counts": counts,
        "outcome_encoding": dict(OUTCOME_ENCODING),
        "complex_valued_target_ids": [row["target_id"] for row in rows if row["complex_valued"]],
        "claim_boundary": CLAIM_BOUNDARY,
        "rendered_artifacts": {key: {"status": "not_emitted"} for key in RENDERED_ARTIFACT_KEYS},
        "rows": rows,
    }


def sanitization_issues(record: object, *, path: str = "$") -> list[MatrixExhibitIssue]:
    """List unsanitized values in ``record`` (recursively), each with its JSON path."""

    issues: list[MatrixExhibitIssue] = []
    if isinstance(record, dict):
        for key, value in record.items():
            child = f"{path}.{key}"
            if not isinstance(key, str):
                issues.append(MatrixExhibitIssue("invalid_key", f"{path}: keys must be strings"))
                continue
            if key.lower() in FORBIDDEN_KEYS:
                issues.append(MatrixExhibitIssue("forbidden_key", f"{child}: key is not allowed in an exhibit"))
            issues.extend(sanitization_issues(value, path=child))
    elif isinstance(record, list):
        for index, value in enumerate(record):
            issues.extend(sanitization_issues(value, path=f"{path}[{index}]"))
    elif isinstance(record, str):
        issues.extend(_string_issues(record, path))
    return issues


def _string_issues(value: str, path: str) -> list[MatrixExhibitIssue]:
    issues: list[MatrixExhibitIssue] = []
    if len(value) > MAX_STRING_LENGTH:
        issues.append(MatrixExhibitIssue("string_too_long", f"{path}: string exceeds {MAX_STRING_LENGTH} characters"))
    if any(ord(char) < 32 and char not in "\n\t" for char in value.replace("\r\n", "\n")):
        issues.append(MatrixExhibitIssue("control_character", f"{path}: control characters are not allowed"))
    if _WINDOWS_ABS_RE.search(value) or value.startswith("\\\\") or _POSIX_ABS_RE.search(value):
        issues.append(MatrixExhibitIssue("absolute_path", f"{path}: absolute or home-relative paths are not allowed"))
    for match in _URL_RE.finditer(value):
        scheme, slashes, host = match.group(1).lower(), match.group(2), match.group(3).lower()
        if scheme == "file":
            issues.append(MatrixExhibitIssue("file_url", f"{path}: file URLs are not allowed"))
        elif slashes and scheme in ("http", "https"):
            bare = host.rsplit("@", 1)[-1].split(":", 1)[0]
            if scheme != "https" or bare not in ALLOWED_URL_HOSTS:
                issues.append(MatrixExhibitIssue("disallowed_url", f"{path}: URL host {bare!r} is not allowed"))
    return issues


def _load(value: object) -> tuple[dict[str, Any] | None, list[MatrixExhibitIssue]]:
    if isinstance(value, dict):
        return dict(value), []
    if isinstance(value, (str, Path)):
        try:
            text = Path(value).read_bytes().decode("utf-8-sig")
        except OSError as exc:
            return None, [MatrixExhibitIssue("read_error", f"failed to read exhibit: {exc}")]
        except UnicodeDecodeError:
            return None, [MatrixExhibitIssue("invalid_encoding", "exhibit must be UTF-8")]
        try:
            loaded = json.loads(text.replace("\r\n", "\n"))
        except json.JSONDecodeError as exc:
            return None, [MatrixExhibitIssue("invalid_json", f"invalid exhibit JSON: {exc.msg}")]
        if isinstance(loaded, dict):
            return loaded, []
    return None, [MatrixExhibitIssue("invalid_shape", "exhibit must be a JSON object")]


def validate_matrix_rank_table_exhibit(
    exhibit: object,
    artifact_root: str | Path | None = None,
) -> MatrixRankTableExhibitValidation:
    """Validate an Appendix A Table 3 exhibit against the committed audit.

    ``artifact_root`` is needed only when a rendered artifact is ``emitted``;
    each emitted file is then checked by digest under that root. Without a
    root, an emitted artifact is reported as ``emitted_artifact_not_checked``.
    """

    data, read_issues = _load(exhibit)
    if data is None:
        return MatrixRankTableExhibitValidation(False, 0, 0, 0, tuple(read_issues))
    issues: list[MatrixExhibitIssue] = []

    def add(code: str, message: str) -> None:
        issues.append(MatrixExhibitIssue(code, message))

    issues.extend(sanitization_issues(data))
    expected = matrix_rank_table_exhibit_record()
    for field in (
        "schema",
        "source_paper_id",
        "source_table",
        "target_suite",
        "table_id",
        "audit_schema",
        "audit_version",
        "outcome_encoding",
    ):
        if data.get(field) != expected[field]:
            add(f"invalid_{field}", f"{field} must be {expected[field]!r}")
    if not isinstance(data.get("claim_boundary"), str) or not data["claim_boundary"].strip():
        add("missing_claim_boundary", "claim_boundary is required")
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        add("invalid_rows", "rows must be a non-empty list")
        rows = []
    expected_rows = expected["rows"]
    if data.get("row_count") != len(rows) or len(rows) != len(expected_rows):
        add("invalid_row_count", f"row_count must equal the {len(expected_rows)} audit rows")
    counts = {key: 0 for key in OUTCOME_ENCODING}
    complex_ids: list[str] = []
    certified = 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            add("invalid_row", f"row {index + 1} must be an object")
            continue
        target_id = row.get("target_id")
        if not isinstance(target_id, str) or ID_RE.fullmatch(target_id) is None:
            add("invalid_row_target_id", f"row {index + 1} target_id must be a stable identifier")
            continue
        if set(row) != set(_ROW_FIELDS):
            add("invalid_row_fields", f"row {target_id} must have exactly the fields {list(_ROW_FIELDS)}")
        outcome = row.get("outcome")
        if outcome in counts:
            counts[outcome] += 1
        if row.get("complex_valued") is True:
            complex_ids.append(target_id)
        if row.get("libreevolve_status") == "certified":
            certified += 1
        reference = expected_rows[index] if index < len(expected_rows) else None
        if reference is None or reference["target_id"] != target_id:
            add("row_order_target_mismatch", f"row {index + 1} must be {reference and reference['target_id']!r}")
            continue
        for field in _ROW_FIELDS[1:]:
            if row.get(field) != reference[field] or type(row.get(field)) is not type(reference[field]):
                add(f"invalid_row_{field}", f"row {target_id} {field} must match the Appendix A audit")
    if data.get("outcome_counts") != counts or counts != EXPECTED_OUTCOME_COUNTS:
        add("invalid_outcome_counts", f"outcome_counts must match the rows and equal {EXPECTED_OUTCOME_COUNTS}")
    expected_complex = sorted(paper_complex_target_ids())
    if data.get("complex_valued_target_ids") != complex_ids or sorted(complex_ids) != expected_complex:
        add("invalid_complex_valued_target_ids", f"complex-valued rows must be exactly {expected_complex}")
    emitted = _validate_rendered_artifacts(data.get("rendered_artifacts"), artifact_root, add)
    return MatrixRankTableExhibitValidation(
        ok=not issues,
        row_count=len(rows),
        certified_row_count=certified,
        emitted_artifact_count=emitted,
        issues=tuple(issues),
    )


def _validate_rendered_artifacts(
    value: object, artifact_root: str | Path | None, add: Any
) -> int:
    if not isinstance(value, dict) or set(value) != set(RENDERED_ARTIFACT_KEYS):
        add("invalid_rendered_artifacts", f"rendered_artifacts must have exactly {list(RENDERED_ARTIFACT_KEYS)}")
        return 0
    emitted = 0
    for key in RENDERED_ARTIFACT_KEYS:
        artifact = value[key]
        if not isinstance(artifact, dict) or artifact.get("status") not in RENDERED_ARTIFACT_STATUSES:
            add("invalid_rendered_artifact", f"{key}.status must be not_emitted or emitted")
            continue
        if artifact["status"] == "not_emitted":
            if set(artifact) != {"status"}:
                add("not_emitted_artifact_has_identity", f"{key} is not_emitted and must carry no file identity")
            continue
        emitted += 1
        if artifact_root is None:
            add("emitted_artifact_not_checked", f"{key} is emitted but no artifact_root was given to check it")
            continue
        declaration = {k: v for k, v in artifact.items() if k != "status"}
        record = matrix_artifact_inventory_record({"kind": key, **declaration}, Path(artifact_root))
        if record["status"] != "verified":
            add(f"rendered_artifact_{record['status']}", f"{key}: {', '.join(record['issues'])}")
    return emitted


def render_matrix_rank_table_markdown(exhibit: Mapping[str, Any]) -> str:
    """Deterministic LF-only Markdown table for a validated exhibit."""

    lines = [
        f"# {exhibit['source_table']} (arXiv:{exhibit['source_paper_id']})",
        "",
        str(exhibit["claim_boundary"]),
        "",
        "| # | <m,n,p> | field | best known | AlphaEvolve | outcome | LibreEvolve |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in exhibit["rows"]:
        m, n, p = row["dimensions"]
        marker = " (complex)" if row["complex_valued"] else ""
        lines.append(
            f"| {row['row_order']} | <{m},{n},{p}>{marker} | {row['field']} | "
            f"{row['best_known_rank']} | {row['alphaevolve_rank']} | {row['outcome']} | "
            f"{row['libreevolve_status']} |"
        )
    counts = exhibit["outcome_counts"]
    lines += [
        "",
        f"matched {counts['matched']}, surpassed {counts['surpassed']}, "
        f"fell behind {counts['fell_behind']}",
        "",
    ]
    return "\n".join(lines)


__all__ = [
    "ALLOWED_URL_HOSTS",
    "CLAIM_BOUNDARY",
    "EXPECTED_OUTCOME_COUNTS",
    "FORBIDDEN_KEYS",
    "MATRIX_RANK_TABLE_EXHIBIT_SCHEMA",
    "MatrixExhibitIssue",
    "MatrixRankTableExhibitValidation",
    "OUTCOME_ENCODING",
    "RENDERED_ARTIFACT_KEYS",
    "SOURCE_PAPER_ID",
    "matrix_rank_table_exhibit_record",
    "render_matrix_rank_table_markdown",
    "sanitization_issues",
    "validate_matrix_rank_table_exhibit",
]
