"""Metamorphic checks for the shipped 2x2 multiplication decomposition."""

from copy import deepcopy
from fractions import Fraction
from itertools import product
import json
from pathlib import Path
import runpy

import pytest

from libreevolve.problems.examples.matrix_multiplication import validate


EXAMPLE = Path(validate.__file__).parent
SEED = runpy.run_path(str(EXAMPLE / "initial_programs" / "seed.py"))["solve"](2)


def transformed(kind):
    terms = deepcopy(SEED)
    if kind in {"permuted", "combined"}:
        terms = terms[3:] + terms[:3]
    if kind in {"sign", "combined"}:
        for factor in (0, 1):
            terms[0][factor] = [-value for value in terms[0][factor]]
    if kind in {"rational", "combined"}:
        # The product of these two scales is one; JSON carries exact fractions.
        for factor, scale in ((0, Fraction(2, 3)), (2, Fraction(3, 2))):
            terms[1][factor] = [str(Fraction(value) * scale) for value in terms[1][factor]]
    if kind == "uncompensated":
        terms[0][0] = [2 * value for value in terms[0][0]]
    if kind == "dropped":
        terms.pop()
    return terms


def basis_results(terms):
    """Evaluate the bilinear form without using any verifier arithmetic."""
    results = []
    for i, j in product(range(4), repeat=2):
        a = [int(index == i) for index in range(4)]
        b = [int(index == j) for index in range(4)]
        actual = [Fraction(0) for _ in range(4)]
        for u, v, w in terms:
            left = sum(Fraction(coefficient) * entry for coefficient, entry in zip(u, a))
            right = sum(Fraction(coefficient) * entry for coefficient, entry in zip(v, b))
            for k in range(4):
                actual[k] += left * right * Fraction(w[k])
        expected = [
            sum(a[row * 2 + inner] * b[inner * 2 + col] for inner in range(2))
            for row in range(2)
            for col in range(2)
        ]
        results.append((actual, expected))
    return results


@pytest.mark.parametrize(
    ("kind", "valid"),
    [("seed", True), ("permuted", True), ("sign", True), ("rational", True),
     ("combined", True), ("uncompensated", False), ("dropped", False)],
)
def test_factor_representation_invariance(kind, valid):
    terms = transformed(kind)
    # Round trip just as a reference candidate's JSON output would be transported.
    terms = json.loads(json.dumps(terms))
    results = basis_results(terms)
    assert len(results) == 16
    assert all(actual == expected for actual, expected in results) is valid
    if not valid:
        assert any(actual != expected for actual, expected in results)

    verdict = validate.verify(terms)
    reference = validate.reference_score(
        str(EXAMPLE), validate.reference_cases(str(EXAMPLE)), [terms]
    )
    source = f"def solve(n=2):\n    return {terms!r}\n"
    metrics = validate.evaluate(source)
    rank = 8 if valid else None
    score = 1.0 / 8 if valid else 0.0
    reason = None if valid else "fixture_mismatch"
    assert verdict["is_valid"] is valid
    assert verdict["rank"] == rank
    assert verdict["inverse_rank"] == score
    assert verdict["reason"] == reason
    assert verdict["tensor_checked"] is valid
    assert verdict["fixture_sets"] == ["smoke_cases", "main_cases"]
    if valid:
        assert verdict["fixture_cases_checked"] == 16
    assert reference == {"is_valid": valid, "score": score, "rank": rank, "reason": reason}
    assert metrics == {"is_valid": valid, "inverse_rank": score, "outputs": verdict}
