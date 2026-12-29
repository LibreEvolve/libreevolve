"""Offline checks for the plateau-triggered two-stage operator."""

import pytest

from libreevolve.core.basin_hopping import BasinStep, run_basin_hopping


def test_perturbation_escapes_a_local_maximum_without_relaxing_refinement() -> None:
    landscape = (2, 1, 0, 4, 5, 4)
    scored: list[int] = []

    def improve(position: int) -> int:
        adjacent = range(max(0, position - 1), min(len(landscape), position + 2))
        return max((x for x in adjacent if x != position), key=landscape.__getitem__)

    def perturb(position: int) -> int:
        return position + 2

    def score(position: int) -> float:
        scored.append(position)
        return landscape[position]

    result = run_basin_hopping(
        generate_config=lambda seed: seed,
        improve=improve,
        perturb=perturb,
        score=score,
        seed=0,
        plateau_steps=2,
        max_steps=6,
    )

    assert scored == [0, 1, 1, 2, 3, 4, 3]
    assert (result.best, result.best_score) == (4, 5)
    assert result.steps == (
        BasinStep("generate_config", 2, True, 2),
        BasinStep("improve", 1, False, 2),
        BasinStep("improve", 1, False, 2),
        BasinStep("perturb", 0, True, 0),
        BasinStep("improve", 4, True, 4),
        BasinStep("improve", 5, True, 5),
        BasinStep("improve", 4, False, 5),
    )


def test_plateau_requires_consecutive_failures_and_jump_never_discards_best() -> None:
    proposals = iter([1, 2, 2, 2])  # tie at 1, improve to 2, then two ties
    jumps: list[int] = []

    def perturb(position: int) -> int:
        jumps.append(position)
        return -3

    result = run_basin_hopping(
        generate_config=lambda seed: seed,
        improve=lambda _: next(proposals),
        perturb=perturb,
        score=float,
        seed=1,
        plateau_steps=2,
        max_steps=5,
    )

    assert jumps == [2]
    assert [step.role for step in result.steps[1:-1]] == ["improve"] * 4
    assert result.steps[-1].role == "perturb"
    assert [step.accepted for step in result.steps] == [True, False, True, False, False, True]
    assert result.steps[-1].local_score == -3
    assert (result.best, result.best_score) == (2, 2)


@pytest.mark.parametrize("invalid", [None, float("nan"), float("inf"), float("-inf")])
def test_invalid_jump_keeps_local_state_and_resets_plateau(invalid: float | None) -> None:
    def score(position: int) -> float | None:
        return invalid if position == 0 else float(position)

    result = run_basin_hopping(
        generate_config=lambda _: 2,
        improve=lambda position: position - 1,
        perturb=lambda _: 0,
        score=score,
        seed=0,
        plateau_steps=1,
        max_steps=3,
    )

    assert result.steps[1:] == (
        BasinStep("improve", 1, False, 2),
        BasinStep("perturb", None, False, 2),
        BasinStep("improve", 1, False, 2),
    )
    assert (result.best, result.best_score) == (2, 2)


def test_invalid_improvement_counts_toward_plateau() -> None:
    result = run_basin_hopping(
        generate_config=lambda _: 2,
        improve=lambda _: 0,
        perturb=lambda position: position + 1,
        score=lambda position: float(position) if position else None,
        seed=0,
        plateau_steps=1,
        max_steps=2,
    )

    assert result.steps[1:] == (
        BasinStep("improve", None, False, 2),
        BasinStep("perturb", 3, True, 3),
    )
    assert (result.best, result.best_score) == (3, 3)


def _unexpected_move(_: int) -> int:
    pytest.fail("no mutation callback should have been called")


def test_zero_budget_scores_only_generated_state_with_seed() -> None:
    scored: list[int] = []

    def score(position: int) -> float:
        scored.append(position)
        return float(position)

    result = run_basin_hopping(
        generate_config=lambda seed: seed,
        improve=_unexpected_move,
        perturb=_unexpected_move,
        score=score,
        seed=17,
        plateau_steps=1,
        max_steps=0,
    )

    assert scored == [17]
    assert result.steps == (BasinStep("generate_config", 17, True, 17),)
    assert (result.best, result.best_score) == (17, 17)


def test_invalid_start_does_not_attempt_refinement() -> None:
    with pytest.raises(ValueError, match="generate_config must produce a state with a finite score"):
        run_basin_hopping(
            generate_config=lambda _: 0,
            improve=_unexpected_move,
            perturb=_unexpected_move,
            score=lambda _: None,
            seed=0,
            plateau_steps=1,
            max_steps=3,
        )


@pytest.mark.parametrize(
    ("max_steps", "plateau_steps", "seed", "field"),
    [(-1, 1, 0, "max_steps"), (True, 1, 0, "max_steps"), (1, 0, 0, "plateau_steps"),
     (1, True, 0, "plateau_steps"), (1, 1, True, "seed")],
)
def test_invalid_schedule_is_rejected_before_callbacks(
    max_steps: int, plateau_steps: int, seed: int, field: str,
) -> None:
    with pytest.raises(ValueError, match=field):
        run_basin_hopping(
            generate_config=_unexpected_move,
            improve=_unexpected_move,
            perturb=_unexpected_move,
            score=float,
            seed=seed,
            plateau_steps=plateau_steps,
            max_steps=max_steps,
        )
