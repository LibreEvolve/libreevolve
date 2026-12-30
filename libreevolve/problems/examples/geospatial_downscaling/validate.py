"""Offline training and explicit post-search scoring for precipitation fields."""
from __future__ import annotations

import json
from importlib.resources import files
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from libreevolve.problems.benchmarks.geospatial import Region


class Evaluation(TypedDict):
    is_valid: bool
    quality: float
    rmse: float
    extreme_skill: float


def training_cases() -> tuple[Region, ...]:
    """Generate only the public rolling-hill regions."""
    from libreevolve.problems.benchmarks.geospatial import generate_region

    return tuple(generate_region(seed) for seed in (101, 102, 103, 104))


def holdout_cases() -> tuple[Region, ...]:
    """Load the separate reporting split from the installed example, never the scaffold."""
    from libreevolve.problems.benchmarks.geospatial import generate_region

    root = files("libreevolve.problems.examples") / "geospatial_downscaling"
    cases = json.loads((root / "held_out" / "regions.json").read_text(encoding="utf-8"))
    return tuple(generate_region(**case) for case in cases)


def _evaluate(code: str, regions: tuple[Region, ...]) -> Evaluation:
    from libreevolve.problems.benchmarks.geospatial import score_downscaler

    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        downscale = namespace.get("downscale")
        if not callable(downscale):
            raise ValueError("missing downscale")
        scores = score_downscaler(downscale, regions)
    except BaseException:
        # Includes candidate SystemExit; the engine bounds runtime externally.
        return Evaluation(is_valid=False, quality=0.0, rmse=0.0, extreme_skill=0.0)
    return Evaluation(
        is_valid=True,
        quality=1.0 / (1.0 + scores.rmse + (1.0 - scores.extreme_skill)),
        rmse=scores.rmse,
        extreme_skill=scores.extreme_skill,
    )


def evaluate(code: str) -> Evaluation:
    """Search fitness uses training regions only."""
    return _evaluate(code, training_cases())


def evaluate_holdout(code: str) -> Evaluation:
    """Report separately on a frozen candidate after search."""
    return _evaluate(code, holdout_cases())
