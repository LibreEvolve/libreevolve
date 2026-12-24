"""Multiple EVOLVE-BLOCK edit boundaries and fixed-skeleton enforcement."""
from __future__ import annotations

import pytest

from libreevolve.core.candidate import (
    CandidateWorkspace,
    EvolveSkeleton,
    apply_candidate_mutation,
    apply_workspace_mutation,
    editable_evolve_spans,
    extract_evolve_blocks,
    extract_evolve_skeleton,
    validate_skeleton_preserved,
)
from libreevolve.core.diff import (
    SKELETON_VIOLATION,
    find_search_spans,
    skeleton_violation,
    span_within_regions,
)

MULTI = (
    "import math\n"
    "\n"
    "# EVOLVE-BLOCK-START heuristic\n"
    "def score(x):\n"
    "    return x\n"
    "# EVOLVE-BLOCK-END\n"
    "\n"
    "LIMIT = 10\n"
    "\n"
    "# EVOLVE-BLOCK-START\n"
    "WEIGHT = 1\n"
    "# EVOLVE-BLOCK-END\n"
    "\n"
    "# EVOLVE-BLOCK-START packer\n"
    "def pack(items):\n"
    "    return sorted(items)\n"
    "# EVOLVE-BLOCK-END\n"
    "\n"
    "def main():\n"
    "    return pack([score(LIMIT), WEIGHT])\n"
)


def _diff(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


# --- parsing ---------------------------------------------------------------


def test_multiple_named_and_indexed_blocks_are_parsed_in_order():
    blocks = extract_evolve_blocks(MULTI)

    assert [block.name for block in blocks] == ["heuristic", "block_1", "packer"]
    assert blocks[0].content == "def score(x):\n    return x"
    assert blocks[1].content == "WEIGHT = 1"
    assert blocks[2].content == "def pack(items):\n    return sorted(items)"
    for block in blocks:
        assert MULTI[block.end_marker_start :].startswith("# EVOLVE-BLOCK-END")
        assert block.content_start <= block.content_end <= block.end_marker_start


def test_skeleton_contains_every_byte_outside_region_interiors():
    skeleton = extract_evolve_skeleton(MULTI)

    assert isinstance(skeleton, EvolveSkeleton)
    assert skeleton.block_names == ("heuristic", "block_1", "packer")
    assert len(skeleton.fixed_segments) == 4
    assert skeleton.fixed_segments[0] == (
        "import math\n\n# EVOLVE-BLOCK-START heuristic\n"
    )
    assert skeleton.fixed_segments[-1].startswith("# EVOLVE-BLOCK-END\n\ndef main():")
    interiors = "".join(MULTI[start:end] for start, end in editable_evolve_spans(MULTI))
    assert len("".join(skeleton.fixed_segments)) + len(interiors) == len(MULTI)


def test_skeleton_is_none_without_blocks_and_raises_when_malformed():
    assert extract_evolve_skeleton("x = 1\n") is None
    with pytest.raises(ValueError, match="malformed_evolve_blocks:missing_end"):
        extract_evolve_skeleton("# EVOLVE-BLOCK-START\nx = 1\n")


# --- diff mode: boundaries per block -----------------------------------------


@pytest.mark.parametrize(
    ("search", "replace", "expected_fragment"),
    [
        ("    return x", "    return x * 2", "    return x * 2\n# EVOLVE-BLOCK-END"),
        ("WEIGHT = 1", "WEIGHT = 3", "WEIGHT = 3\n# EVOLVE-BLOCK-END"),
        ("    return sorted(items)", "    return items[::-1]", "items[::-1]"),
    ],
)
def test_diff_edit_inside_each_block_is_accepted(search, replace, expected_fragment):
    result, err = apply_candidate_mutation(MULTI, _diff(search, replace))

    assert err is None
    assert expected_fragment in result
    assert validate_skeleton_preserved(MULTI, result) is None


def test_diff_edits_across_several_blocks_in_one_response_are_accepted():
    diff = _diff("WEIGHT = 1", "WEIGHT = 2") + "\n" + _diff(
        "    return x", "    return math.sqrt(x)"
    )

    result, err = apply_candidate_mutation(MULTI, diff)

    assert err is None
    assert "WEIGHT = 2" in result and "math.sqrt(x)" in result
    assert extract_evolve_skeleton(result) == extract_evolve_skeleton(MULTI)


@pytest.mark.parametrize(
    "search",
    ["LIMIT = 10", "import math", "def main():", "# EVOLVE-BLOCK-START packer"],
)
def test_diff_edit_of_skeleton_text_fails_with_explicit_violation(search):
    result, err = apply_candidate_mutation(MULTI, _diff(search, "CHANGED = 1"))

    assert result == MULTI
    assert err == "skeleton_violation:search_outside_evolve_blocks"


@pytest.mark.parametrize(
    "search",
    [
        "    return x\n# EVOLVE-BLOCK-END",
        "LIMIT = 10\n\n# EVOLVE-BLOCK-START\nWEIGHT = 1",
        "WEIGHT = 1\n# EVOLVE-BLOCK-END\n\n# EVOLVE-BLOCK-START packer\ndef pack(items):",
    ],
)
def test_diff_spanning_a_block_boundary_fails_with_explicit_violation(search):
    result, err = apply_candidate_mutation(MULTI, _diff(search, "pass"))

    assert result == MULTI
    assert err == "skeleton_violation:search_crosses_evolve_block_boundary"


def test_skeleton_violation_in_later_hunk_rejects_whole_response():
    diff = _diff("WEIGHT = 1", "WEIGHT = 2") + "\n" + _diff("LIMIT = 10", "LIMIT = 99")

    result, err = apply_candidate_mutation(MULTI, diff)

    assert result == MULTI
    assert err == "skeleton_violation:search_outside_evolve_blocks"


def test_text_absent_everywhere_still_reports_search_not_found():
    result, err = apply_candidate_mutation(MULTI, _diff("nowhere = 0", "x = 1"))

    assert result == MULTI
    assert err == "search_not_found"


def test_skeleton_rejection_is_deterministic():
    diff = _diff("LIMIT = 10", "LIMIT = 11")
    outcomes = {apply_candidate_mutation(MULTI, diff) for _ in range(5)}

    assert outcomes == {(MULTI, "skeleton_violation:search_outside_evolve_blocks")}


# --- replacements that parse but reshape the skeleton ------------------------


def test_diff_replacement_injecting_marker_lines_is_rejected():
    # Syntactically valid diff that closes the region early and edits skeleton.
    replace = "WEIGHT = 1\n# EVOLVE-BLOCK-END\nLIMIT = 0\n# EVOLVE-BLOCK-START"

    result, err = apply_candidate_mutation(MULTI, _diff("WEIGHT = 1", replace))

    assert result == MULTI
    assert err == "skeleton_violation:block_count_changed"


def test_diff_replacement_renaming_region_via_markers_is_rejected():
    code = "# EVOLVE-BLOCK-START a\nx = 1\n# EVOLVE-BLOCK-END\n"
    replace = "x = 1\n# EVOLVE-BLOCK-END\n# EVOLVE-BLOCK-START b\nx = 2"

    result, err = apply_candidate_mutation(code, _diff("x = 1", replace))

    assert result == code
    assert err == "skeleton_violation:block_count_changed"


def test_marker_text_inside_a_string_is_not_a_skeleton_change():
    replace = 'WEIGHT = "# EVOLVE-BLOCK-END is just text"'

    result, err = apply_candidate_mutation(MULTI, _diff("WEIGHT = 1", replace))

    assert err is None
    assert replace in result


def test_full_mode_single_block_replacement_with_markers_is_rejected():
    code = "keep = 1\n# EVOLVE-BLOCK-START core\nx = 1\n# EVOLVE-BLOCK-END\ntail = 2\n"
    replacement = "x = 2\n# EVOLVE-BLOCK-END\nkeep = 3\n# EVOLVE-BLOCK-START core2\ny = 1"

    result, err = apply_candidate_mutation(code, replacement, mutation_mode="full")

    assert result == code
    assert err == "skeleton_violation:block_count_changed"


def test_full_mode_named_sections_preserve_skeleton_for_multiple_blocks():
    response = "<<<BLOCK block_1\nWEIGHT = 5\n>>>BLOCK\n<<<BLOCK packer\ndef pack(items):\n    return items\n>>>BLOCK\n"

    result, err = apply_candidate_mutation(MULTI, response, mutation_mode="full")

    assert err is None
    assert "WEIGHT = 5" in result
    assert extract_evolve_skeleton(result) == extract_evolve_skeleton(MULTI)


def test_full_mode_named_section_injecting_markers_is_rejected():
    response = "<<<BLOCK packer\npass\n# EVOLVE-BLOCK-END\nLIMIT = 0\n# EVOLVE-BLOCK-START extra\npass\n>>>BLOCK\n"

    result, err = apply_candidate_mutation(MULTI, response, mutation_mode="full")

    assert result == MULTI
    assert err == "skeleton_violation:block_count_changed"


# --- validate_skeleton_preserved ---------------------------------------------


def test_validate_skeleton_preserved_reports_each_violation_kind():
    assert validate_skeleton_preserved(MULTI, MULTI) is None
    assert validate_skeleton_preserved("x = 1\n", "y = 2\n") is None

    edited_skeleton = MULTI.replace("LIMIT = 10", "LIMIT = 11")
    assert validate_skeleton_preserved(MULTI, edited_skeleton) == (
        "skeleton_violation:fixed_text_changed"
    )
    renamed = MULTI.replace("START packer", "START sorter")
    assert validate_skeleton_preserved(MULTI, renamed) == (
        "skeleton_violation:block_names_changed"
    )
    unmarked = "\n".join(
        line for line in MULTI.splitlines() if "EVOLVE-BLOCK" not in line
    )
    assert validate_skeleton_preserved(MULTI, unmarked) == (
        "skeleton_violation:evolve_blocks_removed"
    )
    broken = MULTI.replace("# EVOLVE-BLOCK-END\n\nLIMIT", "\nLIMIT", 1)
    assert validate_skeleton_preserved(MULTI, broken) == (
        "skeleton_violation:evolve_markers_broken"
    )
    crlf = MULTI.replace("import math\n", "import math\r\n")
    assert validate_skeleton_preserved(MULTI, crlf) == (
        "skeleton_violation:fixed_text_changed"
    )


def test_validate_skeleton_preserved_allows_interior_only_changes():
    candidate = MULTI.replace("WEIGHT = 1", "WEIGHT = 1\nBIAS = 0").replace(
        "    return x\n", "    y = x + 1\n    return y\n"
    )

    assert validate_skeleton_preserved(MULTI, candidate) is None


# --- workspace (multiple files) ----------------------------------------------


def _workspace() -> CandidateWorkspace:
    return CandidateWorkspace(
        {
            "main.py": MULTI,
            "helper.py": "def helper():\n    return 1\n",
            "fixed.py": (
                "BASE = 1\n# EVOLVE-BLOCK-START tune\nSTEP = 2\n# EVOLVE-BLOCK-END\n"
            ),
        },
        "main.py",
    )


def test_workspace_routes_edits_to_blocks_in_several_files():
    response = (
        "<<<FILE main.py\n" + _diff("WEIGHT = 1", "WEIGHT = 4") + "\n>>>FILE\n"
        "<<<FILE fixed.py\n" + _diff("STEP = 2", "STEP = 3") + "\n>>>FILE\n"
    )

    workspace, err = apply_workspace_mutation(_workspace(), response)

    assert err is None
    assert "WEIGHT = 4" in workspace.files["main.py"]
    assert "STEP = 3" in workspace.files["fixed.py"]


def test_workspace_skeleton_edit_in_second_file_rejects_whole_mutation():
    original = _workspace()
    response = (
        "<<<FILE main.py\n" + _diff("WEIGHT = 1", "WEIGHT = 4") + "\n>>>FILE\n"
        "<<<FILE fixed.py\n" + _diff("BASE = 1", "BASE = 9") + "\n>>>FILE\n"
    )

    workspace, err = apply_workspace_mutation(original, response)

    assert workspace is original
    assert err == "fixed.py:skeleton_violation:search_outside_evolve_blocks"


def test_workspace_files_without_blocks_remain_fully_editable():
    response = "<<<FILE helper.py\n" + _diff("    return 1", "    return 2") + "\n>>>FILE\n"

    workspace, err = apply_workspace_mutation(_workspace(), response)

    assert err is None
    assert workspace.files["helper.py"] == "def helper():\n    return 2\n"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            "<<<FILE DELETE fixed.py\n>>>FILE",
            "fixed.py:skeleton_violation:fixed_skeleton_file_deleted",
        ),
        (
            "<<<FILE MOVE fixed.py -> renamed.py\n>>>FILE",
            "fixed.py:skeleton_violation:fixed_skeleton_file_moved",
        ),
    ],
)
def test_workspace_cannot_delete_or_move_fixed_skeleton_files(response, expected):
    original = _workspace()

    workspace, err = apply_workspace_mutation(original, response)

    assert workspace is original
    assert err == expected


def test_workspace_can_still_delete_and_move_unmarked_files():
    workspace, err = apply_workspace_mutation(
        _workspace(), "<<<FILE MOVE helper.py -> util.py\n>>>FILE"
    )
    assert err is None
    assert "util.py" in workspace.files and "helper.py" not in workspace.files

    workspace, err = apply_workspace_mutation(
        _workspace(), "<<<FILE DELETE helper.py\n>>>FILE"
    )
    assert err is None
    assert "helper.py" not in workspace.files


# --- diff.py helpers ---------------------------------------------------------


def test_find_search_spans_returns_original_offsets_with_crlf():
    code = "a = 1\r\nb = 2\r\na = 1\r\n"

    spans = find_search_spans(code, "a = 1\nb = 2")

    assert spans == [(0, 12)]
    assert code[0:12] == "a = 1\r\nb = 2"
    assert find_search_spans(code, "a = 1") == [(0, 5), (14, 19)]
    assert find_search_spans(code, "") == []
    assert find_search_spans(code, "missing") == []


def test_find_search_spans_reports_overlapping_matches():
    assert find_search_spans("aaa", "aa") == [(0, 2), (1, 3)]


def test_span_within_regions_and_violation_code():
    regions = [(10, 20), (30, 40)]

    assert span_within_regions((10, 20), regions)
    assert span_within_regions((32, 35), regions)
    assert not span_within_regions((15, 25), regions)
    assert not span_within_regions((0, 5), regions)
    assert not span_within_regions((0, 5), [])
    assert skeleton_violation("x") == f"{SKELETON_VIOLATION}:x" == "skeleton_violation:x"
