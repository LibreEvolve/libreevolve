"""Offline checks for synthetic downscaling data and scores."""
import numpy as np
import pytest

from libreevolve.problems.benchmarks.geospatial import (
    block_means,
    generate_region,
    score_prediction,
)


@pytest.mark.parametrize("terrain", ["flat", "varied"])
def test_regions_are_reproducible_and_keep_targets_separate(terrain):
    np.random.seed(101)
    expected = np.random.random()
    np.random.seed(101)
    region = generate_region(42, terrain=terrain)
    assert np.random.random() == expected
    again = generate_region(42, terrain=terrain)
    other = generate_region(43, terrain=terrain)
    assert set(vars(region.inputs)) == {"coarse", "elevation"}
    assert region.inputs.coarse.shape == (8, 8)
    assert region.inputs.elevation.shape == region.truth.shape == (32, 32)
    np.testing.assert_array_equal(region.truth, again.truth)
    assert not np.array_equal(region.truth, other.truth)
    np.testing.assert_allclose(block_means(region.truth), region.inputs.coarse)
    if terrain == "flat":
        assert np.ptp(region.inputs.elevation) == 0
    else:
        assert np.ptp(region.inputs.elevation) > 0
    assert not np.shares_memory(region.inputs.coarse, region.truth)


def test_elevation_aware_prediction_beats_baseline():
    for seed in (1, 2, 3):
        region = generate_region(seed)
        coarse, elevation = region.inputs.coarse, region.inputs.elevation
        baseline = np.repeat(np.repeat(coarse, 4, axis=0), 4, axis=1)
        anomaly = elevation - np.repeat(np.repeat(block_means(elevation), 4, axis=0), 4, axis=1)
        informed = baseline + 0.004 * anomaly
        basic_score = score_prediction(baseline, region)
        informed_score = score_prediction(informed, region)
        assert informed_score.rmse < basic_score.rmse
        assert informed_score.extreme_skill > basic_score.extreme_skill
        assert basic_score.extreme_skill == pytest.approx(0.0)


def test_scoring_definition_and_degenerate_baseline():
    region = generate_region(7)
    score = score_prediction(region.truth, region)
    assert score.rmse == 0
    assert score.extreme_skill == 1
    baseline = np.repeat(np.repeat(region.inputs.coarse, 4, axis=0), 4, axis=1)
    # A mass-preserving perturbation makes the score directly calculable.
    pred = baseline.copy()
    pred[::4, ::4] += 0.1
    pred[1::4, ::4] -= 0.1
    mask = region.truth >= np.percentile(region.truth, 95)
    expected = 1 - np.sqrt(np.mean((pred[mask] - region.truth[mask]) ** 2)) / np.sqrt(
        np.mean((baseline[mask] - region.truth[mask]) ** 2)
    )
    assert score_prediction(pred, region).extreme_skill == pytest.approx(expected)
    flat = generate_region(8, terrain="flat")
    flat_baseline = np.repeat(np.repeat(flat.inputs.coarse, 4, axis=0), 4, axis=1)
    assert score_prediction(flat_baseline, flat).extreme_skill == 1
    row, col = np.unravel_index(np.argmax(flat.inputs.coarse), (8, 8))
    flat_baseline[4 * row, 4 * col] += 1
    flat_baseline[4 * row, 4 * col + 1] -= 1
    assert score_prediction(flat_baseline, flat).extreme_skill == 0


def test_offsetting_block_errors_are_rejected():
    region = generate_region(0)
    pred = region.truth.copy()
    pred[:4, :4] += 1
    pred[:4, 4:8] -= 1
    assert np.mean(pred) == pytest.approx(np.mean(region.truth))
    with pytest.raises(ValueError, match="block"):
        score_prediction(pred, region)


@pytest.mark.parametrize("bad", [np.zeros((8, 8)), np.zeros((32, 31)), np.full((32, 32), np.nan), np.full((32, 32), np.inf), [[1], [1, 2]]])
def test_bad_predictions_are_rejected(bad):
    with pytest.raises(ValueError):
        score_prediction(bad, generate_region(0))


@pytest.mark.parametrize("shape", [(32,), (31, 32), (32, 33), (0, 32), (8, 8, 1)])
def test_invalid_block_dimensions(shape):
    with pytest.raises(ValueError):
        block_means(np.zeros(shape))


def test_unknown_terrain_rejected():
    with pytest.raises(ValueError):
        generate_region(0, terrain="ocean")
