"""Offline tests for the sanitized Appendix A Table 3 rank exhibit (#829)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import matrix_exhibits as me
from libreevolve.problems.benchmarks.appendix_a_audit import check_audit
from libreevolve.problems.benchmarks.matrix_artifact_identity import digest_and_size


def codes(result: me.MatrixRankTableExhibitValidation) -> set[str]:
    return {issue.code for issue in result.issues}


@pytest.fixture
def exhibit() -> dict[str, object]:
    return me.matrix_rank_table_exhibit_record()


def test_builtin_exhibit_is_consistent_with_the_audit(exhibit: dict[str, object]) -> None:
    assert check_audit().valid
    result = me.validate_matrix_rank_table_exhibit(exhibit)
    assert result.ok, result.issues
    assert result.row_count == 54
    assert exhibit["outcome_counts"] == {"matched": 38, "surpassed": 14, "fell_behind": 2}
    assert exhibit["complex_valued_target_ids"] == ["mm_3x4x7", "mm_4x4x4", "mm_4x4x8"]
    assert result.certified_row_count == sum(
        1 for row in exhibit["rows"] if row["libreevolve_status"] == "certified"  # type: ignore[index]
    )
    assert result.emitted_artifact_count == 0


def test_builtin_exhibit_is_deterministic() -> None:
    first = json.dumps(me.matrix_rank_table_exhibit_record(), sort_keys=True)
    assert first == json.dumps(me.matrix_rank_table_exhibit_record(), sort_keys=True)
    markdown = me.render_matrix_rank_table_markdown(me.matrix_rank_table_exhibit_record())
    assert "\r" not in markdown and markdown.endswith("\n")
    assert markdown.count("\n| ") == 55  # header + 54 rows
    assert "matched 38, surpassed 14, fell behind 2" in markdown


def test_exhibit_cannot_upgrade_a_paper_claim(exhibit: dict[str, object]) -> None:
    rows = exhibit["rows"]
    assert isinstance(rows, list)
    target = next(row for row in rows if row["libreevolve_status"] != "certified")
    target["libreevolve_status"] = "certified"
    result = me.validate_matrix_rank_table_exhibit(exhibit)
    assert "invalid_row_libreevolve_status" in codes(result)


@pytest.mark.parametrize(
    "field, value, code",
    [
        ("alphaevolve_rank", 47, "invalid_row_alphaevolve_rank"),
        ("best_known_rank", 7.0, "invalid_row_best_known_rank"),
        ("dimensions", [2, 2, 3], "invalid_row_dimensions"),
        ("outcome", "surpassed", "invalid_outcome_counts"),
        ("complex_valued", True, "invalid_complex_valued_target_ids"),
        ("row_order", 2, "invalid_row_row_order"),
        ("field", "C", "invalid_row_field"),
    ],
)
def test_row_tampering_is_detected(
    exhibit: dict[str, object], field: str, value: object, code: str
) -> None:
    exhibit["rows"][0][field] = value  # type: ignore[index]
    assert code in codes(me.validate_matrix_rank_table_exhibit(exhibit))


def test_row_order_and_membership(exhibit: dict[str, object]) -> None:
    rows = exhibit["rows"]
    assert isinstance(rows, list)
    swapped = copy.deepcopy(exhibit)
    swapped["rows"][0], swapped["rows"][1] = swapped["rows"][1], swapped["rows"][0]  # type: ignore[index]
    assert "row_order_target_mismatch" in codes(me.validate_matrix_rank_table_exhibit(swapped))
    dropped = copy.deepcopy(exhibit)
    dropped["rows"].pop()  # type: ignore[union-attr]
    dropped["row_count"] = 53
    assert "invalid_row_count" in codes(me.validate_matrix_rank_table_exhibit(dropped))
    extra = copy.deepcopy(exhibit)
    extra["rows"][0]["note"] = "x"  # type: ignore[index]
    assert "invalid_row_fields" in codes(me.validate_matrix_rank_table_exhibit(extra))


@pytest.mark.parametrize(
    "field, value",
    [
        ("schema", "libreevolve.alphaevolve_matrix_rank_table_exhibit.v0"),
        ("source_paper_id", "2506.13131v2"),
        ("table_id", "table2_matrix_rank_selected"),
        ("audit_version", 2),
        ("outcome_encoding", {"matched": "neutral", "surpassed": "red", "fell_behind": "green"}),
    ],
)
def test_header_rejections(exhibit: dict[str, object], field: str, value: object) -> None:
    exhibit[field] = value
    assert f"invalid_{field}" in codes(me.validate_matrix_rank_table_exhibit(exhibit))


@pytest.mark.parametrize(
    "value, code",
    [
        ("see /home/someone/work/report.json", "absolute_path"),
        ("C:\\Users\\someone\\table.png", "absolute_path"),
        ("~/notes.txt", "absolute_path"),
        ("\\\\fileserver\\share\\x", "absolute_path"),
        ("file:///etc/passwd", "file_url"),
        ("http://arxiv.org/abs/2506.13131", "disallowed_url"),
        ("https://internal.example.net/run/1", "disallowed_url"),
        ("https://user@10.0.0.5:8080/x", "disallowed_url"),
        ("x" * (me.MAX_STRING_LENGTH + 1), "string_too_long"),
        ("bell\x07", "control_character"),
    ],
)
def test_sanitization_rejects_private_values(value: str, code: str) -> None:
    issues = me.sanitization_issues({"nested": [{"text": value}]})
    assert code in {issue.code for issue in issues}
    assert any("$.nested[0].text" in issue.message for issue in issues)


@pytest.mark.parametrize(
    "value",
    [
        "arXiv:2506.13131v1",
        "https://arxiv.org/abs/2506.13131",
        "https://doi.org/10.1038/s41586-022-05172-4",
        "matrix/mm_2x2x2/algorithm.json",
        "line one\r\nline two",
        "<m,n,p> ratio 1/2",
    ],
)
def test_sanitization_accepts_public_values(value: str) -> None:
    assert me.sanitization_issues({"text": value}) == []


@pytest.mark.parametrize("key", ["ocr_text", "source_pdf_excerpt", "api_key", "Hostname", "runner"])
def test_sanitization_rejects_forbidden_keys(exhibit: dict[str, object], key: str) -> None:
    exhibit[key] = "value"
    result = me.validate_matrix_rank_table_exhibit(exhibit)
    assert "forbidden_key" in codes(result)


def test_unsanitized_exhibit_fails_validation(exhibit: dict[str, object]) -> None:
    exhibit["claim_boundary"] = "rendered from /home/someone/private/run"
    assert "absolute_path" in codes(me.validate_matrix_rank_table_exhibit(exhibit))


def _emit(tmp_path: Path, exhibit: dict[str, object], key: str, relative: str) -> None:
    text = me.render_matrix_rank_table_markdown(exhibit).encode("utf-8")
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text)
    sha, size = digest_and_size(text, "lf_normalized")
    exhibit["rendered_artifacts"][key] = {  # type: ignore[index]
        "status": "emitted",
        "path": relative,
        "sha256": sha,
        "bytes": size,
        "digest_policy": "lf_normalized",
        "source_rights": {"origin": "libreevolve_generated", "license": "Apache-2.0", "redistributable": True},
    }


def test_emitted_artifact_is_verified_by_digest(tmp_path: Path, exhibit: dict[str, object]) -> None:
    _emit(tmp_path, exhibit, "plain_text_table", "exhibits/table3.md")
    assert "emitted_artifact_not_checked" in codes(me.validate_matrix_rank_table_exhibit(exhibit))
    result = me.validate_matrix_rank_table_exhibit(exhibit, tmp_path)
    assert result.ok, result.issues
    assert result.emitted_artifact_count == 1
    # A CRLF checkout of the same file still verifies under lf_normalized.
    path = tmp_path / "exhibits/table3.md"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert me.validate_matrix_rank_table_exhibit(exhibit, tmp_path).ok
    path.write_bytes(b"tampered\n")
    assert "rendered_artifact_hash_mismatch" in codes(me.validate_matrix_rank_table_exhibit(exhibit, tmp_path))


@pytest.mark.parametrize("relative", ["../table3.md", "exhibits/../../table3.md", "NUL.md"])
def test_emitted_artifact_rejects_path_traversal(
    tmp_path: Path, exhibit: dict[str, object], relative: str
) -> None:
    _emit(tmp_path / "inner", exhibit, "rendered_table", "table3.md")
    exhibit["rendered_artifacts"]["rendered_table"]["path"] = relative  # type: ignore[index]
    result = me.validate_matrix_rank_table_exhibit(exhibit, tmp_path / "inner")
    assert "rendered_artifact_unsafe_path" in codes(result)


def test_not_emitted_artifact_carries_no_identity(exhibit: dict[str, object]) -> None:
    exhibit["rendered_artifacts"]["rendered_table"]["sha256"] = "0" * 64  # type: ignore[index]
    assert "not_emitted_artifact_has_identity" in codes(me.validate_matrix_rank_table_exhibit(exhibit))
    exhibit["rendered_artifacts"] = {"rendered_table": {"status": "not_emitted"}}
    assert "invalid_rendered_artifacts" in codes(me.validate_matrix_rank_table_exhibit(exhibit))


def test_exhibit_loads_crlf_json_file(tmp_path: Path, exhibit: dict[str, object]) -> None:
    path = tmp_path / "exhibit.json"
    path.write_bytes(json.dumps(exhibit, indent=2).replace("\n", "\r\n").encode("utf-8"))
    assert me.validate_matrix_rank_table_exhibit(path).ok
    path.write_bytes(b"\xff\xfe")
    assert codes(me.validate_matrix_rank_table_exhibit(path)) == {"invalid_encoding"}
    path.write_text("[]", encoding="utf-8")
    assert codes(me.validate_matrix_rank_table_exhibit(path)) == {"invalid_shape"}
