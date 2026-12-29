"""Offline synthetic precipitation downscaling data and scoring.

Only ``Region.inputs`` belongs to a candidate; ``Region.truth`` stays with the
scorer. This is a data separation convention, not an execution sandbox.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import fsum
from typing import Literal

import numpy as np
from numpy.typing import NDArray

Grid = list[list[float]]
FloatGrid = NDArray[np.float64]
BLOCK = 4
COARSE_SHAPE = (8, 8)
FINE_SHAPE = (32, 32)
MASS_ATOL = 1e-8


@dataclass(frozen=True)
class CandidateInputs:
    coarse: FloatGrid
    elevation: FloatGrid


@dataclass(frozen=True)
class Region:
    inputs: CandidateInputs
    truth: FloatGrid


@dataclass(frozen=True)
class Scores:
    rmse: float
    extreme_skill: float


def _grid(value: object, shape: tuple[int, int], name: str) -> FloatGrid:
    try:
        raw = np.asarray(value)
        if np.iscomplexobj(raw):
            raise ValueError(f"{name} must be real")
        grid = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite numeric grid") from exc
    if grid.shape != shape or not np.isfinite(grid).all():
        raise ValueError(f"{name} must be finite and have shape {shape}")
    return grid


def block_means(fine_grid: object) -> FloatGrid:
    """Return the means of the 64 aligned 4 by 4 fine-grid blocks."""
    fine = _grid(fine_grid, FINE_SHAPE, "fine grid")
    with np.errstate(over="ignore", invalid="ignore"):
        means = fine.reshape(8, BLOCK, 8, BLOCK).mean(axis=(1, 3))
    if not np.isfinite(means).all():
        raise ValueError("block means must be finite")
    return means


def _expand(coarse: FloatGrid) -> FloatGrid:
    return np.repeat(np.repeat(coarse, BLOCK, axis=0), BLOCK, axis=1)


def generate_region(seed: int, *, terrain: Literal["flat", "varied", "ridge"] = "varied") -> Region:
    """Generate an independent region using a local random generator.

    Flat terrain has constant elevation and block-constant precipitation.
    Rolling hills and narrow ridges induce within-block orographic anomalies;
    coarse observations are always derived from the resulting fine truth.
    """
    if terrain not in ("flat", "varied", "ridge"):
        raise ValueError("terrain must be 'flat', 'varied' or 'ridge'")
    rng = np.random.default_rng(seed)
    base = rng.uniform(5.0, 15.0, size=COARSE_SHAPE)
    if terrain == "flat":
        elevation = np.full(FINE_SHAPE, 500.0)
    elif terrain == "ridge":
        y, x = np.indices(FINE_SHAPE)
        crest = rng.uniform(10, 22) + 0.5 * (y - 16)
        elevation = 300 + 1100 * np.exp(-0.5 * ((x - crest) / 1.5) ** 2)
    else:
        y, x = np.mgrid[0:32, 0:32]
        phase = rng.uniform(0, 2 * np.pi, size=2)
        elevation = (500 + 300 * np.sin(x / 7 + phase[0])
                     + 250 * np.cos(y / 6 + phase[1])
                     + rng.normal(0, 45, size=FINE_SHAPE))
    anomaly = elevation - _expand(block_means(elevation))
    truth = _expand(base) + 0.004 * anomaly
    coarse = block_means(truth)
    return Region(CandidateInputs(coarse, elevation), truth)


def score_prediction(prediction: object, region: Region) -> Scores:
    """Validate and score a prediction, raising ValueError for invalid grids.

    Each 4x4 block mean must match its coarse observation with absolute
    tolerance 1e-8 and zero relative tolerance. RMSE covers all fine cells.
    Extreme skill is 1 - candidate RMSE / baseline RMSE on cells whose truth
    is at or above the truth's 95th percentile (NumPy's linear interpolation).
    The baseline repeats each coarse value within its block. If baseline error
    is zero, skill is 1 for zero candidate error and 0 otherwise. Skill may be
    negative and is not clipped.
    """
    pred = _grid(prediction, FINE_SHAPE, "prediction")
    truth = _grid(region.truth, FINE_SHAPE, "truth")
    coarse = _grid(region.inputs.coarse, COARSE_SHAPE, "coarse")
    if not np.allclose(block_means(truth), coarse, rtol=0, atol=MASS_ATOL):
        raise ValueError("truth block means do not match coarse observations")
    if not np.allclose(block_means(pred), coarse, rtol=0, atol=MASS_ATOL):
        raise ValueError("prediction block means do not match coarse observations")
    mask = truth >= np.percentile(truth, 95, method="linear")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        rmse = float(np.sqrt(np.mean((pred - truth) ** 2)))
        extreme_error = float(np.sqrt(np.mean((pred[mask] - truth[mask]) ** 2)))
        baseline_error = float(np.sqrt(np.mean((_expand(coarse)[mask] - truth[mask]) ** 2)))
        skill = (1.0 if extreme_error == 0 else 0.0) if baseline_error == 0 else 1 - extreme_error / baseline_error
    if not np.isfinite([rmse, extreme_error, baseline_error, skill]).all():
        raise ValueError("score must be finite")
    return Scores(rmse, skill)


def score_downscaler(downscale: Callable[[Grid, Grid], Grid], regions: Sequence[Region]) -> Scores:
    """Score a callable on independent copies of the inputs, weighting regions equally."""
    if not regions:
        raise ValueError("at least one region is required")
    scores = []
    for region in regions:
        inputs = region.inputs
        prediction = downscale(inputs.coarse.tolist(), inputs.elevation.tolist())
        if not isinstance(prediction, list) or any(
            not isinstance(row, list)
            or any(isinstance(cell, bool) or not isinstance(cell, (float, int)) for cell in row)
            for row in prediction
        ):
            raise ValueError("downscale must return a nested list of real numbers")
        scores.append(score_prediction(prediction, region))
    return Scores(
        rmse=fsum(score.rmse for score in scores) / len(scores),
        extreme_skill=fsum(score.extreme_skill for score in scores) / len(scores),
    )
