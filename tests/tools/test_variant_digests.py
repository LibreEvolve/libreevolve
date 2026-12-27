import json

import pytest

from libreevolve.population.program import Program
from libreevolve.tools.sensemaking_view import compare_variants


def program(name, code, **files):
    return Program(id=name, files={"main.py": code, **files})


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
