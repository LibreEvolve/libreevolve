import base64
import hashlib
import json
import sys

import pytest

from libreevolve.population.program import Program
from libreevolve.tools.sensemaking_view import compare_variants


def program(name, code, **files):
    return Program(id=name, files={"main.py": code, **files})


@pytest.mark.parametrize("payload", [b"\x00input", b""])
@pytest.mark.parametrize("storage", ["inline", "copy"])
@pytest.mark.parametrize("reverse", [False, True])
def test_static_materialization_changes_are_reported(tmp_path, payload, storage, reverse):
    copy = tmp_path / "input.bin"
    copy.write_bytes(payload)
    metadata = {"path": "input.bin", "kind": "binary", "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest()}
    content = ({"content_b64": base64.b64encode(payload).decode("ascii")}
               if storage == "inline" else {"source_copy_path": str(copy)})
    before = Program(id="a", code="open('input.bin', 'rb').read()\n", static_files=(metadata,))
    after = Program(id="b", code=before.code, static_files=({**metadata, **content},))
    if reverse:
        before, after = after, before
    result = compare_variants(before, after)
    assert result["status"] == "changed"
    assert result["files_changed"] == 1
    assert (result["lines_added"], result["lines_deleted"]) == (0, 0)
    assert result["outside_editable_regions"] is None
    assert result["review_reasons"] == ["binary_change_unmeasured"]


def test_static_inline_and_copy_with_same_digest_are_unchanged(tmp_path):
    payload = b"\x00input"
    copy = tmp_path / "input.bin"
    copy.write_bytes(payload)
    metadata = {"path": "input.bin", "kind": "binary", "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest()}
    inline = Program(id="a", code="pass\n", static_files=(
        {**metadata, "content_b64": base64.b64encode(payload).decode("ascii")},))
    copied = Program(id="b", code="pass\n", static_files=(
        {**metadata, "source_copy_path": str(copy)},))
    for before, after in ((inline, copied), (copied, inline)):
        result = compare_variants(before, after)
        assert result["status"] == "unchanged"
        assert result["files_changed"] == 0
        assert result["review_reasons"] == []


def test_small_constant_and_no_source_leak():
    before = program("before", "def f(x):\n    return x + 1\n")
    after = program("after", "def f(x):\n    return x + 2\n")
    result = compare_variants(before, after)
    assert (result["before_id"], result["after_id"]) == ("before", "after")
    assert (result["lines_added"], result["lines_deleted"]) == (1, 1)
    assert result["edit_class"] == "constant_retuning"
    assert result["ast_before"] == result["ast_after"]
    assert "return x" not in json.dumps(result)


def test_broad_rewrite_and_exact_cutoff():
    before = program("a", "a\nb\nc\nd\n")
    after = program("b", "a\nb\nx\ny\n")
    result = compare_variants(before, after, broad_edit_line_ratio=0.5)
    assert result["line_ratio"] == 0.5
    assert "broad_edit" in result["review_reasons"]
    assert "broad_edit" not in compare_variants(before, after, broad_edit_line_ratio=0.51)["review_reasons"]


def test_support_file_addition_and_deletion():
    before = program("a", "x = 1\n", **{"support.txt": "one\ntwo\n"})
    after = program("b", "x = 1\n", **{"new.txt": "three\n"})
    result = compare_variants(before, after)
    assert (result["lines_added"], result["lines_deleted"]) == (1, 2)
    assert result["files_changed"] == 2
    assert result["outside_editable_regions"] is None


def test_missing_invalid_and_empty_are_distinct():
    empty = program("empty", "")
    assert compare_variants(empty, empty)["line_ratio"] == 0
    missing = compare_variants(None, empty)
    assert missing["status"] == "missing_source"
    assert missing["lines_added"] is None
    bad = compare_variants(program("a", "x = 1\n"), program("b", "x = (\n"))
    assert bad["status"] == "parse_error"
    assert bad["ast_after"] is None
    assert bad["lines_added"] == 1
    assert compare_variants(empty, empty)["status"] == "unchanged"


def test_regions_require_evidence():
    old = "head = 0\n# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\n"
    inside = old.replace("x = 1", "x = 2")
    outside = old.replace("head = 0", "head = 1")
    assert compare_variants(program("a", old), program("b", inside))["outside_editable_regions"] is False
    result = compare_variants(program("a", old), program("b", outside))
    assert result["outside_editable_regions"] is True
    assert "outside_editable_regions" in result["review_reasons"]
    assert compare_variants(program("a", "x=1"), program("b", "x=2"))["outside_editable_regions"] is None
    assert compare_variants(program("a", old, **{"s.txt": "a"}), program("b", inside, **{"s.txt": "b"}))["outside_editable_regions"] is None


@pytest.mark.parametrize("cutoff", [-0.1, 1.1, float("nan"), True])
def test_invalid_cutoff(cutoff):
    with pytest.raises(ValueError):
        compare_variants(program("a", ""), program("b", ""), broad_edit_line_ratio=cutoff)


def test_removed_marked_file_and_mixed_scope():
    marked = "# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\n"
    before = program("a", "x = 1\n", **{"marked.py": marked, "other.txt": "a\n"})
    after = program("b", "x = 1\n", **{"other.txt": "b\n"})
    result = compare_variants(before, after)
    assert result["outside_editable_regions"] is True
    assert result["lines_deleted"] == 4


def test_parse_errors_on_each_side_and_unchanged_invalid_source():
    bad = program("bad", "def broken(:\n")
    good = program("good", "x = 1\n")
    assert compare_variants(bad, good)["ast_before"] is None
    assert compare_variants(bad, good)["ast_after"] is not None
    assert compare_variants(bad, bad)["status"] == "parse_error"
    assert compare_variants(bad, bad)["ast_delta"] is None


def test_zero_cutoff_does_not_flag_unchanged():
    empty = program("empty", "")
    assert "broad_edit" not in compare_variants(empty, empty, broad_edit_line_ratio=0)["review_reasons"]


def test_entry_point_switch_changes_status_without_changing_files():
    files = {"a.py": "def evaluate(): return 1\n", "b.py": "def evaluate(): return 2\n"}
    before = Program(id="a", files=files, primary_file="a.py")
    after = Program(id="b", files=files, primary_file="b.py")
    result = compare_variants(before, after)
    assert result["status"] == "changed"
    assert result["entry_point_changed"] is True
    assert (result["files_changed"], result["lines_added"], result["lines_deleted"]) == (0, 0, 0)
    assert result["line_ratio"] == 0
    assert compare_variants(before, before)["entry_point_changed"] is False
    assert compare_variants(None, after)["entry_point_changed"] is None


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_form_feed_inside_comment_is_not_a_line_boundary(newline):
    before = program("a", "# disabled\fx = 1" + newline)
    after = program("b", "# disabled" + newline + "x = 1" + newline)
    result = compare_variants(before, after)
    assert (result["lines_added"], result["lines_deleted"]) == (2, 1)
    assert result["line_ratio"] == 1
    assert result["ast_after"] > result["ast_before"]
    assert "broad_edit" in result["review_reasons"]


def test_deep_expression_classifier_failure_keeps_counts():
    terms = ["x"] * 600
    before = program("a", "value = " + " + ".join(terms) + "\n")
    terms[-1] = "y"
    after = program("b", "value = " + " + ".join(terms) + "\n")
    result = compare_variants(before, after)
    assert result["status"] == "changed"
    assert result["edit_class"] == "unclassifiable"
    assert result["ast_before"] == result["ast_after"] > 0
    assert (result["lines_added"], result["lines_deleted"], result["files_changed"]) == (1, 1, 1)


def test_large_hex_literal_classifier_failure_keeps_counts():
    before = program("a", "x = 1\n")
    after = program("b", "x = 0x" + "F" * 4000 + "\n")
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(sys.int_info.default_max_str_digits)
        result = compare_variants(before, after)
    finally:
        sys.set_int_max_str_digits(previous_limit)

    assert result["status"] == "changed"
    assert result["edit_class"] == "unclassifiable"
    assert result["ast_before"] == result["ast_after"] == 5
    assert result["ast_delta"] == 0
    assert (result["lines_added"], result["lines_deleted"], result["files_changed"]) == (1, 1, 1)
    assert result["review_reasons"] == ["broad_edit"]
