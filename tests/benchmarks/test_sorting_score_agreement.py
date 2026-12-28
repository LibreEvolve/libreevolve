"""Differential checks for the plain sorting quickstart's two scoring paths."""

from collections import Counter
import json

import pytest

from libreevolve.problems.examples.sorting import validate


# Every candidate is deterministic and returns only JSON-compatible values.
CANDIDATES = {
    "correct": "return sorted(lst)",
    "drop_duplicates": "return sorted(set(lst))",
    "reverse": "return sorted(lst, reverse=True)",
    "boolean_zero": "return [False if x == 0 else x for x in sorted(lst)]",
    "boolean_one": "return [True if x == 1 else x for x in sorted(lst)]",
    "replace_value": "return [x + 1 for x in sorted(lst)]",
    "malformed": "return None",
}


def _source(body, decoration="plain", newline="\n"):
    if decoration == "decorated":
        source = (
            '# A comment before the candidate.\n'
            '"""A module docstring."""\n'
            'def sort_list(lst):\n'
            '    """Return a candidate result."""\n'
            '    # A comment inside the function.\n'
            f'    {body}  # A trailing comment.\n'
        )
    else:
        source = f"def sort_list(lst):\n    {body}\n"
    return source.replace("\n", newline)


def _outputs(source, cases):
    namespace = {}
    exec(compile(source, "<candidate>", "exec"), namespace)  # noqa: S102
    outputs = [namespace["sort_list"](list(case)) for case in cases]
    # Exercise the same JSON representation delivered to the reference scorer.
    return json.loads(json.dumps(outputs, allow_nan=False))


def _exact_count(cases, outputs):
    """Count ascending plain-int permutations without the validator's checker."""
    count = 0
    for case, output in zip(cases, outputs):
        if (
            type(output) is list
            and all(type(value) is int for value in output)
            and len(output) == len(case)
            and Counter(output) == Counter(case)
            and all(left <= right for left, right in zip(output, output[1:]))
        ):
            count += 1
    return count


@pytest.mark.parametrize("name", CANDIDATES)
def test_evaluate_and_reference_score_agree_with_independent_count(name):
    source = _source(CANDIDATES[name])
    cases = validate.reference_cases("")
    outputs = _outputs(source, cases)
    cascade = validate.evaluate(source)
    reference = validate.reference_score("", cases, outputs)

    if name == "malformed":
        assert cascade["is_valid"] is reference["is_valid"] is False
        assert cascade["accuracy"] == reference["score"] == 0.0
        assert cascade["outputs"]["reason"] == reference["reason"] == "malformed_output"
    else:
        count = _exact_count(cases, outputs)
        if name == "correct":
            assert count == len(cases)
        else:
            # Includes empty and other cases that can still pass a flawed candidate.
            assert 0 < count < len(cases)
        assert cascade["is_valid"] is reference["is_valid"] is True
        assert cascade["outputs"]["reason"] is reference["reason"] is None
        assert cascade["accuracy"] == reference["score"] == count / len(cases)
        assert cascade["outputs"]["case_count"] == len(cases)
        assert len(cascade["outputs"]["failures"]) == len(cases) - count


@pytest.mark.parametrize("name", CANDIDATES)
@pytest.mark.parametrize("decoration", ["plain", "decorated"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_source_format_does_not_change_scores(name, decoration, newline):
    cases = validate.reference_cases("")
    baseline = _source(CANDIDATES[name])
    variant = _source(CANDIDATES[name], decoration, newline)
    baseline_outputs = _outputs(baseline, cases)
    variant_outputs = _outputs(variant, cases)
    assert variant_outputs == baseline_outputs
    assert validate.evaluate(variant) == validate.evaluate(baseline)
    assert validate.reference_score("", cases, variant_outputs) == validate.reference_score(
        "", cases, baseline_outputs
    )
