"""Offline checks for synthetic downscaling data and scores."""
import json
from pathlib import Path
from runpy import run_path

import numpy as np
import pytest

from libreevolve.cli_benchmarks import problem_source, scaffold_problem
from libreevolve.problems.benchmarks.geospatial import (
    block_means,
    generate_region,
    score_downscaler,
    score_prediction,
)
from libreevolve.problems.examples.geospatial_downscaling import validate
from libreevolve.problems.examples.geospatial_downscaling.initial_programs.seed import downscale
from libreevolve.problems.loader import load_problem


@pytest.mark.parametrize("terrain", ["flat", "varied", "ridge"])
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


RESIDUAL = """
import numpy as np

def downscale(coarse_grid, fine_elevation):
    blocks = np.asarray(fine_elevation).reshape(8, 4, 8, 4)
    anomaly = blocks - blocks.mean(axis=(1, 3), keepdims=True)
    rainfall = np.asarray(coarse_grid)[:, None, :, None] + 0.003 * anomaly
    return rainfall.reshape(32, 32).tolist()
"""


def test_seed_interpolates_between_centers_and_preserves_mass():
    y, x = np.indices((8, 8))
    coarse = 2.0 * y + x
    fine = np.asarray(downscale(coarse.tolist(), np.zeros((32, 32)).tolist()))
    np.testing.assert_allclose(block_means(fine), coarse)
    # Interior blocks of a linear field need no mass correction.
    centers = (np.arange(4, 28) + 0.5) / 4 - 0.5
    np.testing.assert_allclose(fine[4:28, 4:28], 2 * centers[:, None] + centers)


def test_residual_beats_conservative_bilinear_on_both_splits():
    (seed,) = load_problem(problem_source("geospatial_downscaling")).initial_programs
    for evaluate, regions in (
        (validate.evaluate, validate.training_cases()),
        (validate.evaluate_holdout, validate.holdout_cases()),
    ):
        baseline = evaluate(seed)
        informed = evaluate(RESIDUAL)
        assert baseline["is_valid"] and informed["is_valid"]
        scores = [score_downscaler(downscale, [region]) for region in regions]
        assert baseline["rmse"] == pytest.approx(np.mean([s.rmse for s in scores]))
        assert baseline["extreme_skill"] == pytest.approx(np.mean([s.extreme_skill for s in scores]))
        assert informed["rmse"] < baseline["rmse"]
        assert informed["extreme_skill"] > baseline["extreme_skill"]
        assert 0 < baseline["quality"] < informed["quality"] <= 1


def test_callable_sees_only_copied_inputs():
    region = generate_region(3)
    original = generate_region(3)

    def mutate(coarse, elevation):
        prediction = downscale(coarse, elevation)
        coarse[0].clear()
        elevation.clear()
        return prediction

    assert score_downscaler(mutate, [region]) == score_downscaler(downscale, [original])
    np.testing.assert_array_equal(region.inputs.coarse, original.inputs.coarse)
    np.testing.assert_array_equal(region.inputs.elevation, original.inputs.elevation)


@pytest.mark.parametrize("code", [
    "downscale = None",
    "def downscale(c, e): raise SystemExit()",
    "def downscale(c, e): return c",
    "def downscale(c, e): return [[float('nan')] * 32] * 32",
    "def downscale(c, e): return [[0.0] * 32] * 32",
    "def downscale(c, e): return [[str(c[i//4][j//4]) for j in range(32)] for i in range(32)]",
])
def test_invalid_candidate_fails_entire_split(code):
    for evaluate in (validate.evaluate, validate.evaluate_holdout):
        result = evaluate(code)
        assert result["is_valid"] is False
        assert result["quality"] == 0


def test_scaffold_and_prompt_exclude_reporting_cases(tmp_path: Path):
    source = problem_source("geospatial_downscaling")
    problem = load_problem(source)
    assert problem.held_out is not None
    cases = json.loads((source / "held_out/regions.json").read_text(encoding="utf-8"))
    material = "\n".join(problem.prompt_material().values())
    assert "regions.json" not in material
    assert all(str(case["seed"]) not in material for case in cases)
    assert all(set(ws.files) == {ws.primary_file} for ws in problem.initial_workspaces)
    dest = tmp_path / "rain"
    scaffold_problem(source.name, dest)
    assert not (dest / "held_out").exists()
    (seed,) = load_problem(dest).initial_programs
    result = run_path(str(dest / "validate.py"))["evaluate"](seed)
    assert result["is_valid"]
    assert set(result) == {"is_valid", *(metric["name"] for metric in problem.metrics)}
    assert result == validate.evaluate(seed)


def test_reporting_terrain_is_separate_from_search(monkeypatch):
    observed = []

    def record_region(seed, *, terrain="varied"):
        observed.append((seed, terrain))
        return generate_region(seed, terrain=terrain)

    monkeypatch.setattr("libreevolve.problems.benchmarks.geospatial.generate_region", record_region)
    with monkeypatch.context() as patch:
        patch.setattr(validate, "holdout_cases", lambda: pytest.fail("training read holdout"))
        assert validate.evaluate(RESIDUAL)["is_valid"]
    training = observed.copy()
    observed.clear()
    monkeypatch.setattr(validate, "training_cases", lambda: pytest.fail("holdout read training"))
    assert validate.evaluate_holdout(RESIDUAL)["is_valid"]
    assert {seed for seed, _ in training}.isdisjoint(seed for seed, _ in observed)
    assert {terrain for _, terrain in training} == {"varied"}
    assert {terrain for _, terrain in observed} == {"flat", "ridge"}


def test_roadmap_lists_runnable_geospatial_example():
    roadmap = (Path(__file__).resolve().parents[2] / "docs/roadmap.md").read_text(encoding="utf-8")
    available = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    assert "geospatial_downscaling/README.md" in available
    assert "problems/benchmarks/geospatial.py" in available
