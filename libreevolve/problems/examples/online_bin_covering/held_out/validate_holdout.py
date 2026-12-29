"""Separate post-search evaluation on longer streams with independent seeds."""

from libreevolve.problems.examples.online_bin_covering.validate import (
    Policy,
    Stream,
    score_code,
    score_policy,
)


def held_out_cases() -> list[Stream]:
    return [
        {"family": "uniform", "seed": 70931, "count": 384},
        {"family": "weibull", "seed": 70932, "count": 384},
        {"family": "uniform", "seed": 70933, "count": 512},
        {"family": "weibull", "seed": 70934, "count": 512},
    ]


def evaluate_holdout(candidate: Policy | str) -> dict:
    """Use a fresh policy or its source after search, never for selection."""
    if isinstance(candidate, str):
        return score_code(candidate, held_out_cases())
    return score_policy(candidate, held_out_cases())
