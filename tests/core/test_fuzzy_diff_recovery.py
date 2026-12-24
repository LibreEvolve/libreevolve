"""Opt-in whitespace/indentation-tolerant SEARCH/REPLACE recovery (issue #292)."""
from __future__ import annotations

import json

import pytest

from libreevolve.core.candidate import editable_evolve_spans, validate_skeleton_preserved
from libreevolve.core.diff import (
    FUZZY_MATCH_BOUNDS_EXCEEDED,
    FUZZY_REINDENT_UNSAFE,
    FuzzyMatchPolicy,
    apply_diff,
    apply_diff_detailed,
)

POLICY = FuzzyMatchPolicy()


def _diff(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


CODE = (
    "def pack(items, capacity):\n"
    "    bins = []\n"
    "    for item in items:\n"
    "        placed = place_first_fit(bins, item, capacity)\n"
    "        if not placed:\n"
    "            bins.append([item])\n"
    "    return bins\n"
)


# --- exact matching stays first and unchanged -------------------------------


def test_exact_match_runs_first_and_does_not_use_fuzzy():
    diff = _diff("    return bins", "    return sorted(bins)")
    application = apply_diff_detailed(CODE, diff, fuzzy=POLICY)
    assert application.error is None
    assert "    return sorted(bins)\n" in application.code
    assert application.fuzzy_match_used is False
    assert application.metadata()["fuzzy_match_used"] is False
    assert application.blocks[0].strategy == "exact"
    assert application.blocks[0].fuzzy_outcome == "not_attempted"


def test_fuzzy_is_opt_in_and_default_behavior_is_unchanged():
    drifted = "    for item in items:   \n        placed = place_first_fit(bins, item, capacity)"
    diff = _diff(drifted, "    for item in reversed(items):\n        placed = None")
    assert apply_diff(CODE, diff) == (CODE, "search_not_found")
    application = apply_diff_detailed(CODE, diff)
    assert application.error == "search_not_found"
    assert application.blocks[-1].fuzzy_outcome == "not_attempted"


def test_exact_ambiguity_is_never_rescued_by_fuzzy():
    code = "x = compute_value(1)\nx = compute_value(1)\n"
    application = apply_diff_detailed(
        code, _diff("x = compute_value(1)", "x = 2"), fuzzy=POLICY
    )
    assert application.error == "ambiguous_search_match"
    assert application.code == code


# --- whitespace drift ---------------------------------------------------------


def test_trailing_whitespace_drift_in_search_is_recovered():
    search = (
        "    for item in items:  \n"
        "        placed = place_first_fit(bins, item, capacity)\t"
    )
    replace = (
        "    for item in sorted(items, reverse=True):\n"
        "        placed = place_first_fit(bins, item, capacity)"
    )
    new_code, error = apply_diff(CODE, _diff(search, replace), fuzzy=POLICY)
    assert error is None
    assert "    for item in sorted(items, reverse=True):\n" in new_code
    assert new_code.count("place_first_fit") == 1


def test_trailing_whitespace_drift_in_code_is_recovered():
    code = CODE.replace("    bins = []\n", "    bins = []   \n")
    search = "    bins = []\n    for item in items:"
    application = apply_diff_detailed(
        code, _diff(search, "    bins = [[]]\n    for item in items:"), fuzzy=POLICY
    )
    assert application.error is None
    assert "    bins = [[]]\n" in application.code
    assert application.fuzzy_match_used is True


def test_blank_line_with_whitespace_matches_empty_line():
    code = "def f():\n    a = compute_a()\n    \n    return a\n"
    search = "    a = compute_a()\n\n    return a"
    application = apply_diff_detailed(
        code, _diff(search, "    a = compute_a()\n\n    return a + 1"), fuzzy=POLICY
    )
    assert application.error is None
    assert application.code.endswith("    return a + 1\n")


def test_crlf_target_keeps_crlf_line_endings():
    code = CODE.replace("\n", "\r\n")
    search = "    bins = []  \n    for item in items:"
    application = apply_diff_detailed(
        code, _diff(search, "    bins = list()\n    for item in items:"), fuzzy=POLICY
    )
    assert application.error is None
    assert "    bins = list()\r\n    for item in items:\r\n" in application.code
    assert "\n" not in application.code.replace("\r\n", "")


# --- indentation drift --------------------------------------------------------


def test_uniform_indentation_drift_reindents_replacement():
    search = (
        "for item in items:\n"
        "    placed = place_first_fit(bins, item, capacity)\n"
        "    if not placed:\n"
        "        bins.append([item])"
    )
    replace = (
        "for item in items:\n"
        "    placed = place_best_fit(bins, item, capacity)\n"
        "    if not placed:\n"
        "        bins.append([item])\n"
        "\n"
        "        log_new_bin(item)"
    )
    application = apply_diff_detailed(CODE, _diff(search, replace), fuzzy=POLICY)
    assert application.error is None
    assert application.code == (
        "def pack(items, capacity):\n"
        "    bins = []\n"
        "    for item in items:\n"
        "        placed = place_best_fit(bins, item, capacity)\n"
        "        if not placed:\n"
        "            bins.append([item])\n"
        "\n"
        "            log_new_bin(item)\n"
        "    return bins\n"
    )
    metadata = application.metadata()
    assert metadata["fuzzy_match_used"] is True
    assert metadata["fuzzy_block_indexes"] == [0]
    assert metadata["fuzzy_outcomes"] == ["matched"]
    json.dumps(metadata)


def test_over_indented_search_is_shifted_left():
    search = (
        "            if not placed:\n"
        "                bins.append([item])"
    )
    replace = (
        "            if not placed:\n"
        "                bins.append([item, 0])"
    )
    application = apply_diff_detailed(CODE, _diff(search, replace), fuzzy=POLICY)
    assert application.error is None
    assert "        if not placed:\n            bins.append([item, 0])\n" in application.code


def test_tab_indented_target_receives_tab_indentation():
    code = "def f():\n\tvalue = compute_value()\n\treturn value\n"
    search = "    value = compute_value()\n    return value"
    replace = "    value = compute_value()\n    if value:\n        return value\n    return 0"
    application = apply_diff_detailed(code, _diff(search, replace), fuzzy=POLICY)
    assert application.error is None
    assert application.code == (
        "def f():\n\tvalue = compute_value()\n\tif value:\n\t    return value\n\treturn 0\n"
    )


def test_non_uniform_indentation_change_is_not_matched():
    search = (
        "for item in items:\n"
        "placed = place_first_fit(bins, item, capacity)"
    )
    application = apply_diff_detailed(CODE, _diff(search, "pass_through()"), fuzzy=POLICY)
    assert application.error == "search_not_found"
    assert application.blocks[-1].fuzzy_outcome == "no_match"
    assert application.code == CODE


def test_replacement_dedented_past_search_indent_fails_closed():
    search = "    if not placed:\n        bins.append([item])"
    replace = "    if not placed:\nbins.append([item])"
    application = apply_diff_detailed(CODE, _diff(search, replace), fuzzy=POLICY)
    assert application.error == FUZZY_REINDENT_UNSAFE
    assert application.blocks[-1].fuzzy_outcome == "reindent_unsafe"
    assert application.code == CODE


# --- ambiguous fuzzy matches ---------------------------------------------------


def test_ambiguous_fuzzy_match_fails_closed():
    code = (
        "def a():\n    total = add_numbers(x, y)\n    return total\n"
        "class B:\n    def b(self):\n        total = add_numbers(x, y)\n        return total\n"
    )
    search = "total = add_numbers(x, y)\nreturn total"
    application = apply_diff_detailed(code, _diff(search, "return 0"), fuzzy=POLICY)
    assert application.error == "ambiguous_search_match"
    assert application.blocks[-1].fuzzy_outcome == "ambiguous"
    assert application.code == code
    assert application.fuzzy_match_used is False


def test_whitespace_only_differences_between_candidates_still_ambiguous():
    code = "result = combine_values(a, b)   \nresult = combine_values(a, b)\t\n"
    application = apply_diff_detailed(
        code, _diff("  result = combine_values(a, b)", "result = 0"), fuzzy=POLICY
    )
    assert application.error == "ambiguous_search_match"


def test_failed_later_block_leaves_no_partial_edit():
    code = "first_value = make_first()\nsecond_value = 2\nsecond_value = 2\n"
    diff = (
        _diff("first_value = make_first()  ", "first_value = make_other()")
        + "\n"
        + _diff("second_value = 2 ", "second_value = 3")
    )
    application = apply_diff_detailed(code, diff, fuzzy=POLICY)
    assert application.error == "ambiguous_search_match"
    assert application.code == code
    assert [block.strategy for block in application.blocks] == ["fuzzy", "none"]
    assert application.fuzzy_match_used is False


# --- below-threshold matches ---------------------------------------------------


def test_near_miss_with_content_change_is_below_threshold():
    search = "    for item in items:  \n        placed = place_first_fit(bins, item, cap)"
    application = apply_diff_detailed(CODE, _diff(search, "    pass"), fuzzy=POLICY)
    assert application.error == "search_not_found"
    assert application.blocks[-1].fuzzy_outcome == "no_match"


def test_short_generic_search_is_below_min_significant_chars():
    code = "def f():\n    return x\n"
    application = apply_diff_detailed(
        code, _diff("return x ", "return y"), fuzzy=POLICY
    )
    assert application.error == "search_not_found"
    assert application.blocks[-1].fuzzy_outcome == "below_min_significant_chars"
    lenient = FuzzyMatchPolicy(min_significant_chars=4)
    application = apply_diff_detailed(
        code, _diff("return x ", "return y"), fuzzy=lenient
    )
    assert application.error is None
    assert application.code == "def f():\n    return y\n"


def test_search_longer_than_code_is_no_match():
    application = apply_diff_detailed(
        "value = compute()\n",
        _diff("value = compute() \nsecond_line = more()\nthird = x()", "x"),
        fuzzy=POLICY,
    )
    assert application.error == "search_not_found"
    assert application.blocks[-1].fuzzy_outcome == "no_match"


# --- deterministic bounds ------------------------------------------------------


def test_search_line_bound_fails_closed():
    search = "\n".join(f"line_number_{index} = {index} " for index in range(5))
    code = "\n".join(f"line_number_{index} = {index}" for index in range(5)) + "\n"
    policy = FuzzyMatchPolicy(max_search_lines=4)
    application = apply_diff_detailed(code, _diff(search, "x = 1"), fuzzy=policy)
    assert application.error == FUZZY_MATCH_BOUNDS_EXCEEDED
    assert application.blocks[-1].fuzzy_outcome == "search_too_large"


def test_comparison_budget_fails_closed_before_scanning():
    code = "".join(f"value_{index} = {index}\n" for index in range(50))
    search = "value_10 = 10 \nvalue_11 = 11"
    policy = FuzzyMatchPolicy(max_line_comparisons=10)
    application = apply_diff_detailed(code, _diff(search, "x = 1"), fuzzy=policy)
    assert application.error == FUZZY_MATCH_BOUNDS_EXCEEDED
    assert application.blocks[-1].fuzzy_outcome == "comparison_budget_exceeded"
    assert apply_diff_detailed(code, _diff(search, "x = 1"), fuzzy=POLICY).error is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_search_lines": 0},
        {"max_line_comparisons": -1},
        {"min_significant_chars": True},
        {"max_search_lines": 1.5},
    ],
)
def test_policy_rejects_invalid_bounds(kwargs):
    with pytest.raises(ValueError):
        FuzzyMatchPolicy(**kwargs)


def test_fuzzy_result_is_deterministic():
    search = "for item in items:\n    placed = place_first_fit(bins, item, capacity)"
    replace = "for item in items:\n    placed = None"
    results = {
        apply_diff_detailed(CODE, _diff(search, replace), fuzzy=POLICY).code
        for _ in range(5)
    }
    assert len(results) == 1


# --- editable regions (EVOLVE-BLOCK interiors) ---------------------------------


SKELETON = (
    "def helper_scoring(x):\n"
    "    return compute_score(x)\n"
    "\n"
    "# EVOLVE-BLOCK-START heuristic\n"
    "def heuristic(x):\n"
    "    return compute_score(x) * 2\n"
    "# EVOLVE-BLOCK-END\n"
    "\n"
    "def tail_helper():\n"
    "    value = finalize_result()\n"
    "    return value\n"
)


def test_fuzzy_match_inside_region_is_applied_and_preserves_skeleton():
    regions = editable_evolve_spans(SKELETON)
    search = "def heuristic(x):  \n    return compute_score(x) * 2"
    replace = "def heuristic(x):\n    return compute_score(x) * 3"
    application = apply_diff_detailed(
        SKELETON, _diff(search, replace), fuzzy=POLICY, editable_regions=regions
    )
    assert application.error is None
    assert application.fuzzy_match_used is True
    assert "* 3" in application.code
    assert validate_skeleton_preserved(SKELETON, application.code) is None


def test_unique_fuzzy_match_in_skeleton_is_rejected():
    regions = editable_evolve_spans(SKELETON)
    search = "value = finalize_result() \nreturn value"
    application = apply_diff_detailed(
        SKELETON, _diff(search, "return None"), fuzzy=POLICY, editable_regions=regions
    )
    assert application.error == "skeleton_violation:outside_editable_regions"
    assert application.blocks[-1].fuzzy_outcome == "outside_editable_regions"
    assert application.code == SKELETON


def test_fuzzy_match_crossing_region_boundary_is_rejected():
    regions = editable_evolve_spans(SKELETON)
    search = "    return compute_score(x) * 2 \n# EVOLVE-BLOCK-END"
    application = apply_diff_detailed(
        SKELETON, _diff(search, "    return 0\n# EVOLVE-BLOCK-END"),
        fuzzy=POLICY,
        editable_regions=regions,
    )
    assert application.error == "skeleton_violation:crosses_editable_region_boundary"
    assert application.code == SKELETON


def test_exact_match_outside_regions_is_rejected():
    regions = editable_evolve_spans(SKELETON)
    application = apply_diff_detailed(
        SKELETON,
        _diff("    value = finalize_result()", "    value = None"),
        fuzzy=POLICY,
        editable_regions=regions,
    )
    assert application.error == "skeleton_violation:outside_editable_regions"
    assert application.code == SKELETON


def test_regions_shift_after_earlier_block_changes_length():
    code = (
        "# EVOLVE-BLOCK-START a\n"
        "first_value = make_first()\n"
        "# EVOLVE-BLOCK-END\n"
        "fixed_skeleton_line = keep()\n"
        "# EVOLVE-BLOCK-START b\n"
        "second_value = make_second()\n"
        "# EVOLVE-BLOCK-END\n"
    )
    regions = editable_evolve_spans(code)
    diff = (
        _diff(
            "first_value = make_first()",
            "first_value = make_first()\nextra_value = make_extra()",
        )
        + "\n"
        + _diff("  second_value = make_second()  ", "  second_value = make_other()")
    )
    application = apply_diff_detailed(code, diff, fuzzy=POLICY, editable_regions=regions)
    assert application.error is None
    assert [block.strategy for block in application.blocks] == ["exact", "fuzzy"]
    assert "second_value = make_other()\n" in application.code
    assert validate_skeleton_preserved(code, application.code) is None
    shifted = editable_evolve_spans(application.code)
    for block in application.blocks:
        assert any(start <= block.start and block.end <= end for start, end in shifted)
