"""Exact modeled costs and numerical acceptance boundaries for kernel tiling."""

import numpy as np
import pytest

from libreevolve.problems.examples.kernel_tiling import validate


def test_tile_efficiency_pins_partial_tile_costs():
    assert validate.tile_efficiency(3, 5, 4, (2, 3, 3)) == (47 / 79) * (60 / 144)


def test_shape_sized_tiles_score_one_across_the_corpus():
    result = validate.evaluate("def choose_tiles(m, n, k): return (m, n, k)")

    assert result == {"is_valid": True, "efficiency": 1.0, "outputs": {"reason": None}}


def test_first_shape_eight_tiles_has_pinned_corpus_mean():
    result = validate.evaluate(
        "def choose_tiles(m, n, k): return (8, 8, 8) if (m, n, k) == (16, 16, 16) else (m, n, k)"
    )

    assert result["is_valid"]
    assert result["efficiency"] == (4 + 3 / 5) / 5


@pytest.mark.parametrize(
    ("array_value", "error", "is_valid"),
    [
        (0.0, 0.5e-10, True),
        (0.0, 1.1e-10, False),
        (1.0, 1.0e-9, True),
        (1.0, 4.0e-9, False),
    ],
    ids=("inside-absolute", "outside-absolute", "inside-relative", "outside-relative"),
)
def test_last_shape_single_entry_tolerance_boundary(
    monkeypatch: pytest.MonkeyPatch, array_value: float, error: float, is_valid: bool
):
    class FixedArrays:
        def standard_normal(self, shape: tuple[int, int]) -> np.ndarray:
            return np.full(shape, array_value, dtype=np.float64)

    monkeypatch.setattr(validate.np.random, "default_rng", lambda seed: FixedArrays())
    original_blocked_product = validate.blocked_product
    calls = 0

    def perturb_last_shape(
        a: np.ndarray, b: np.ndarray, tiles: tuple[int, int, int]
    ) -> np.ndarray:
        nonlocal calls
        calls += 1
        result = original_blocked_product(a, b, tiles)
        if calls == len(validate.SHAPES):
            result[0, 0] += error
        return result

    monkeypatch.setattr(validate, "blocked_product", perturb_last_shape)
    result = validate.evaluate("def choose_tiles(m, n, k): return (m, n, k)")

    assert result["is_valid"] is is_valid
    if is_valid:
        assert result["efficiency"] == 1.0
        assert result["outputs"]["reason"] is None
    else:
        assert result["efficiency"] == 0.0
        assert result["outputs"]["reason"] == "incorrect_product"
