"""Focused offline coverage for explicit MAP-Elites archive rebinning."""

from __future__ import annotations

import math

import pytest

from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program


AXES = ["descriptor:x", "descriptor:y", "descriptor:z"]
BOUNDS = {axis: [0.0, 1.0] for axis in AXES}


def _program(program_id: str, value: float, fitness: float = 0.5) -> Program:
    return Program(
        id=program_id,
        code=f"value = {value!r}\n",
        fitness=fitness,
        evaluation={
            "is_valid": True,
            "metadata": {"descriptors": {"x": value, "y": 0.5, "z": 0.5}},
        },
    )


def _archive(bounds: dict | None = None) -> MAPElites:
    return MAPElites(
        bins=2,
        elite_archive_size=20,
        descriptor_axes=AXES,
        descriptor_bounds=bounds or BOUNDS,
        fixed_descriptor_model=True,
    )


def test_rebin_widens_both_sides_and_does_not_mutate_source():
    archive = _archive()
    programs = [_program("middle", 0.5), _program("low", 0.2), _program("high", 0.8)]
    for program in programs:
        archive.add(program)
    before = archive.state_snapshot()

    result = archive.rebin({AXES[0]: [-2.0, 3.0]})

    assert archive.state_snapshot() == before
    assert result["archive"].descriptor_bounds[AXES[0]] == (-2.0, 3.0)
    assert result["archive_rebin"]["old_bounds"][AXES[0]] == [0.0, 1.0]
    assert result["archive_rebin"]["new_bounds"][AXES[0]] == [-2.0, 3.0]
    assert result["archive"]._grid


def test_rebin_collision_ties_and_input_order_are_deterministic():
    programs = [_program("zeta", 0.2), _program("alpha", 0.8)]
    outcomes = []
    for ordered in (programs, list(reversed(programs))):
        archive = _archive()
        for program in ordered:
            archive.add(program)
        result = archive.rebin({AXES[0]: [-2.0, 4.0]})
        outcomes.append(result["archive_rebin"])
        collision, = result["archive_rebin"]["collisions"]
        assert collision["program_ids"] == ["alpha", "zeta"]
        assert collision["retained_program_ids"] == ["alpha"]
        assert result["archive_rebin"]["displaced_program_ids"] == ["zeta"]
        assert result["archive"]._grid[next(iter(result["archive"]._grid))].fitness == 0.5
    assert outcomes[0] == outcomes[1]


def test_rebin_unchanged_bounds_preserves_best_fitness_and_snapshot_restores():
    archive = _archive()
    programs = [_program("a", 0.25, 0.4), _program("best", 0.75, 0.9)]
    for program in programs:
        archive.add(program)

    unchanged = archive.rebin({AXES[0]: [0.25, 0.75]})
    assert unchanged["archive"].descriptor_bounds == archive.descriptor_bounds

    result = archive.rebin({AXES[0]: [-2.0, 0.75]})
    replacement = result["archive"]
    assert replacement.descriptor_bounds[AXES[0]] == (-2.0, 1.0)
    assert max(program.fitness for program in replacement._elite) == 0.9
    snapshot = result["archive_rebin"]["replacement_snapshot"]
    restored = _archive(
        {axis: list(bounds) for axis, bounds in replacement.descriptor_bounds.items()}
    )
    restored.restore_state_snapshot(snapshot, {program.id: program for program in programs})
    assert restored.state_snapshot() == snapshot


@pytest.mark.parametrize(
    "observations",
    [
        {AXES[0]: [math.inf]},
        {AXES[0]: [math.nan]},
        {"descriptor:unknown": [2.0]},
    ],
)
def test_rebin_invalid_observations_leave_source_unchanged(observations):
    archive = _archive()
    archive.add(_program("kept", 0.5))
    before = archive.state_snapshot()
    with pytest.raises(ValueError):
        archive.rebin(observations)
    assert archive.state_snapshot() == before


def test_rebin_refuses_unsupported_policy_and_uncalibrated_archives():
    archive = _archive()
    with pytest.raises(ValueError, match="unsupported MAP-Elites rebin policy"):
        archive.rebin({}, policy="discard_collisions")
    with pytest.raises(ValueError, match="calibrated"):
        MAPElites(bins=2).rebin({})
