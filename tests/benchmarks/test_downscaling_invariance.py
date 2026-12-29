"""Independent spatial rearrangement oracle for synthetic downscaling scores."""

import numpy as np
import pytest

from libreevolve.problems.benchmarks.geospatial import (
    BLOCK,
    COARSE_SHAPE,
    FINE_SHAPE,
    CandidateInputs,
    Region,
    Scores,
    score_prediction,
)


def _reference_score(prediction: np.ndarray, truth: np.ndarray) -> Scores:
    """Compute both metrics with scalar loops and a sorted linear quantile."""
    coarse = np.empty(COARSE_SHAPE, dtype=float)
    for row in range(COARSE_SHAPE[0]):
        for col in range(COARSE_SHAPE[1]):
            total = 0.0
            for dy in range(BLOCK):
                for dx in range(BLOCK):
                    total += float(truth[row * BLOCK + dy, col * BLOCK + dx])
            coarse[row, col] = total / (BLOCK * BLOCK)

    values = sorted(float(value) for value in truth.flat)
    position = 0.95 * (len(values) - 1)
    lower = int(position)
    fraction = position - lower
    threshold = values[lower] + fraction * (values[lower + 1] - values[lower])

    squared_error = 0.0
    extreme_squared_error = 0.0
    baseline_extreme_squared_error = 0.0
    extreme_count = 0
    for row in range(FINE_SHAPE[0]):
        for col in range(FINE_SHAPE[1]):
            actual = float(truth[row, col])
            residual = float(prediction[row, col]) - actual
            squared_error += residual * residual
            if actual >= threshold:
                extreme_squared_error += residual * residual
                baseline_residual = coarse[row // BLOCK, col // BLOCK] - actual
                baseline_extreme_squared_error += baseline_residual * baseline_residual
                extreme_count += 1

    rmse = (squared_error / (FINE_SHAPE[0] * FINE_SHAPE[1])) ** 0.5
    extreme_error = (extreme_squared_error / extreme_count) ** 0.5
    baseline_error = (baseline_extreme_squared_error / extreme_count) ** 0.5
    if baseline_error == 0.0:
        skill = 1.0 if extreme_error == 0.0 else 0.0
    else:
        skill = 1.0 - extreme_error / baseline_error
    return Scores(rmse=rmse, extreme_skill=skill)


def _fixture() -> tuple[Region, np.ndarray, np.ndarray]:
    """Build tied-tail truth and valid ordinary and deliberately poor forecasts."""
    block_values = np.arange(64, dtype=float).reshape(COARSE_SHAPE)
    block_values.flat[-8:] = 63.0
    pattern = np.array(
        [[-1.5, -0.5, 0.5, 1.5], [-0.5, 0.5, 1.5, -1.5],
         [0.5, 1.5, -1.5, -0.5], [1.5, -1.5, -0.5, 0.5]],
        dtype=float,
    )
    truth = np.empty(FINE_SHAPE, dtype=float)
    for row in range(COARSE_SHAPE[0]):
        for col in range(COARSE_SHAPE[1]):
            truth[row * BLOCK:(row + 1) * BLOCK, col * BLOCK:(col + 1) * BLOCK] = (
                block_values[row, col] + pattern
            )
    coarse = block_values.copy()
    region = Region(inputs=CandidateInputs(coarse=coarse, elevation=truth.copy()), truth=truth)

    # Both residual fields sum to zero within each block, so each prediction
    # preserves every observed coarse mean. The large aligned error makes the
    # second prediction worse than the flat baseline on the tied extreme tail.
    ordinary = np.empty_like(truth)
    poor = np.empty_like(truth)
    poor_pattern = np.array(
        [[-12.0, 4.0, 4.0, 4.0], [4.0, -12.0, 4.0, 4.0],
         [4.0, 4.0, -12.0, 4.0], [4.0, 4.0, 4.0, -12.0]],
        dtype=float,
    )
    for row in range(COARSE_SHAPE[0]):
        for col in range(COARSE_SHAPE[1]):
            region_slice = (slice(row * BLOCK, (row + 1) * BLOCK), slice(col * BLOCK, (col + 1) * BLOCK))
            ordinary[region_slice] = block_values[row, col] + 0.25 * pattern
            poor[region_slice] = block_values[row, col] + poor_pattern
    return region, ordinary, poor


def _rearrange(
    region: Region, *predictions: np.ndarray
) -> tuple[Region, tuple[np.ndarray, ...]]:
    """Permute coarse cells and apply matching pixel permutations per block."""
    cell_order = np.random.default_rng(914).permutation(64).reshape(COARSE_SHAPE)
    pixel_order = np.random.default_rng(2718).permutation(BLOCK * BLOCK)

    def move_fine(grid: np.ndarray) -> np.ndarray:
        source_blocks = grid.reshape(8, BLOCK, 8, BLOCK).transpose(0, 2, 1, 3).reshape(64, -1)
        moved = np.empty_like(source_blocks)
        for destination, source in enumerate(cell_order.flat):
            moved[destination] = source_blocks[source, pixel_order]
        return moved.reshape(8, 8, BLOCK, BLOCK).transpose(0, 2, 1, 3).reshape(FINE_SHAPE)

    coarse = region.inputs.coarse.flat[cell_order.flat].reshape(COARSE_SHAPE)
    elevation = move_fine(region.inputs.elevation)
    truth = move_fine(region.truth)
    transformed = Region(inputs=CandidateInputs(coarse=coarse, elevation=elevation), truth=truth)
    return transformed, tuple(move_fine(prediction) for prediction in predictions)


def _assert_scores_match(actual: Scores, expected: Scores) -> None:
    # The loop oracle accumulates in a different order from NumPy reductions;
    # 2e-12 comfortably covers floating-point summation only.
    assert actual.rmse == pytest.approx(expected.rmse, rel=2e-12, abs=2e-12)
    assert actual.extreme_skill == pytest.approx(expected.extreme_skill, rel=2e-12, abs=2e-12)


def test_scores_match_independent_oracle_and_survive_spatial_rearrangement():
    region, ordinary, poor = _fixture()
    threshold = np.sort(region.truth, axis=None)[int(0.95 * (region.truth.size - 1))]
    assert np.count_nonzero(region.truth == threshold) > 1
    assert np.count_nonzero(region.truth >= threshold) > 1

    for prediction in (ordinary, poor):
        _assert_scores_match(score_prediction(prediction, region), _reference_score(prediction, region.truth))
    assert score_prediction(poor, region).extreme_skill < 0.0

    transformed, (moved_ordinary, moved_poor) = _rearrange(region, ordinary, poor)
    np.testing.assert_allclose(transformed.inputs.coarse, region.inputs.coarse.ravel()[
        np.random.default_rng(914).permutation(64)
    ].reshape(COARSE_SHAPE))
    for original, moved in ((ordinary, moved_ordinary), (poor, moved_poor)):
        before = score_prediction(original, region)
        after = score_prediction(moved, transformed)
        _assert_scores_match(before, _reference_score(original, region.truth))
        _assert_scores_match(after, _reference_score(moved, transformed.truth))
        assert after.rmse == pytest.approx(before.rmse, rel=2e-12, abs=2e-12)
        assert after.extreme_skill == pytest.approx(before.extreme_skill, rel=2e-12, abs=2e-12)


def test_global_mass_preserving_two_block_violation_is_rejected_after_rearrangement():
    region, _, _ = _fixture()
    invalid = region.truth.copy()
    invalid[:BLOCK, :BLOCK] += 1.0
    invalid[:BLOCK, BLOCK:2 * BLOCK] -= 1.0
    assert np.mean(invalid) == pytest.approx(np.mean(region.truth))
    with pytest.raises(ValueError, match="block"):
        score_prediction(invalid, region)

    transformed, (moved_invalid,) = _rearrange(region, invalid)
    assert np.mean(moved_invalid) == pytest.approx(np.mean(transformed.truth))
    with pytest.raises(ValueError, match="block"):
        score_prediction(moved_invalid, transformed)
