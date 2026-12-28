"""Offline, seeded tests for evaluator-supplied descriptors and CVT-MAP-Elites.

Evaluator fixtures run as local subprocesses; no model requests are made.
"""

from __future__ import annotations

import math
import random
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import (
    EVALUATE_CONTRACT_REASONS,
    CascadeEvaluator,
    EvaluateContractError,
    _split_evaluator_descriptors,
)
from libreevolve.population.cvt_elites import (
    CVT_ARCHIVE_SCHEMA,
    DESCRIPTOR_VALIDATION_REASONS,
    CVTArchive,
    DescriptorAxis,
    DescriptorSpace,
    DescriptorValidationError,
    cvt_centroid_digest,
    generate_cvt_centroids,
)
from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

SPACE = {"speed": [0.0, 10.0], "memory": [-1.0, 1.0], "depth": [0, 4]}


def _program(pid: str, fitness: float, descriptors: object = None, **kwargs) -> Program:
    evaluation: dict = {"is_valid": True}
    if descriptors is not None:
        evaluation["metadata"] = {"descriptors": descriptors}
    evaluation.update(kwargs.pop("evaluation", {}))
    return Program(id=pid, code=f"x = {pid!r}\n", fitness=fitness, evaluation=evaluation, **kwargs)


# --- descriptor space ------------------------------------------------------


def test_space_from_mapping_and_records_preserve_declared_order():
    space = DescriptorSpace.from_config(SPACE)
    assert space.names == ("speed", "memory", "depth")
    assert space.dimensions == 3
    records = DescriptorSpace.from_config(space.to_dict()["axes"])
    assert records == space
    assert DescriptorSpace.from_config(space) is space


def test_space_validate_accepts_mapping_and_vector_in_axis_order():
    space = DescriptorSpace.from_config(SPACE)
    by_name = space.validate({"depth": 4, "speed": 2.5, "memory": -1.0})
    assert list(by_name) == ["speed", "memory", "depth"]
    assert by_name == {"speed": 2.5, "memory": -1.0, "depth": 4.0}
    assert space.validate([2.5, -1.0, 4]) == by_name
    assert space.validate((0.0, 1.0, 0.0)) == {"speed": 0.0, "memory": 1.0, "depth": 0.0}
    np.testing.assert_allclose(space.normalize(by_name), [0.25, 0.0, 1.0])


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ({"speed": 1.0, "memory": 0.0}, "missing_declared_descriptors"),
        ({"speed": 1.0, "memory": 0.0, "depth": 1, "extra": 0.0}, "undeclared_descriptors"),
        ([1.0, 0.0], "missing_declared_descriptors"),
        ([1.0, 0.0, 1.0, 1.0], "undeclared_descriptors"),
        ({"speed": True, "memory": 0.0, "depth": 1}, "invalid_descriptor_type"),
        ({"speed": "1", "memory": 0.0, "depth": 1}, "invalid_descriptor_type"),
        ({"speed": None, "memory": 0.0, "depth": 1}, "invalid_descriptor_type"),
        ({"speed": math.nan, "memory": 0.0, "depth": 1}, "nonfinite_descriptor"),
        ([math.inf, 0.0, 1.0], "nonfinite_descriptor"),
        ([10**400, 0.0, 1.0], "nonfinite_descriptor"),
        ({"speed": 10.000001, "memory": 0.0, "depth": 1}, "descriptor_out_of_bounds"),
        ({"speed": 1.0, "memory": -1.5, "depth": 1}, "descriptor_out_of_bounds"),
        ({1: 1.0, "speed": 1.0, "memory": 0.0, "depth": 1}, "invalid_descriptors"),
        ("1,2,3", "invalid_descriptors"),
        (3.0, "invalid_descriptors"),
    ],
)
def test_space_validate_rejects_without_clamping(raw, reason):
    space = DescriptorSpace.from_config(SPACE)
    with pytest.raises(DescriptorValidationError) as caught:
        space.validate(raw)
    assert caught.value.reason == reason
    assert caught.value.reason in DESCRIPTOR_VALIDATION_REASONS


@pytest.mark.parametrize(
    "config",
    [
        {},
        [],
        {"a": [1.0, 1.0]},
        {"a": [2.0, 1.0]},
        {"a": [0.0, math.inf]},
        {"a": [0.0, True]},
        {"a": [0.0]},
        {"a": [-1e308, 1e308]},
        {"bad name!": [0.0, 1.0]},
        {"": [0.0, 1.0]},
        [{"name": "a", "bounds": [0, 1]}, {"name": "a", "bounds": [0, 1]}],
        [{"name": "a", "bounds": [0, 1], "extra": 1}],
        "a",
        {f"d{i}": [0, 1] for i in range(65)},
    ],
)
def test_space_rejects_invalid_declarations(config):
    with pytest.raises(ValueError):
        DescriptorSpace.from_config(config)


def test_descriptor_error_rejects_unknown_reason():
    with pytest.raises(ValueError, match="unknown descriptor validation reason"):
        DescriptorValidationError("made_up", "x")
    assert DESCRIPTOR_VALIDATION_REASONS <= EVALUATE_CONTRACT_REASONS


# --- seeded CVT centroids ---------------------------------------------------


@pytest.mark.parametrize("dimensions", [1, 2, 3, 7, 20, 64])
def test_centroids_are_deterministic_for_arbitrary_dimensionality(dimensions):
    first = generate_cvt_centroids(dimensions, 16, seed=123, samples=800, iterations=20)
    second = generate_cvt_centroids(dimensions, 16, seed=123, samples=800, iterations=20)
    assert first.shape == (16, dimensions)
    assert np.array_equal(first, second)
    assert cvt_centroid_digest(first) == cvt_centroid_digest(second)
    assert np.all(first >= 0.0) and np.all(first <= 1.0)
    assert len({tuple(row) for row in first.tolist()}) == 16


def test_centroids_depend_on_seed_and_are_read_only():
    a = generate_cvt_centroids(2, 8, seed=1)
    b = generate_cvt_centroids(2, 8, seed=2)
    assert not np.array_equal(a, b)
    assert cvt_centroid_digest(a) != cvt_centroid_digest(b)
    with pytest.raises(ValueError):
        a[0, 0] = 0.5


def test_centroid_generation_does_not_touch_global_random_state():
    random.seed(99)
    np.random.seed(99)
    py_state = random.getstate()
    np_state = np.random.get_state()
    generate_cvt_centroids(3, 10, seed=5)
    CVTArchive(SPACE, 10, seed=5)
    assert random.getstate() == py_state
    after = np.random.get_state()
    assert after[0] == np_state[0] and np.array_equal(after[1], np_state[1])


def test_lloyd_iterations_spread_centroids_over_the_unit_square():
    centroids = generate_cvt_centroids(2, 4, seed=0, samples=4000, iterations=100)
    # Four CVT cells of the unit square converge near the quadrant centres.
    targets = np.array([[0.25, 0.25], [0.25, 0.75], [0.75, 0.25], [0.75, 0.75]])
    for target in targets:
        assert np.min(np.linalg.norm(centroids - target, axis=1)) < 0.05


@pytest.mark.parametrize(
    "kwargs",
    [
        {"dimensions": 0, "n_centroids": 2, "seed": 0},
        {"dimensions": 65, "n_centroids": 2, "seed": 0},
        {"dimensions": 2, "n_centroids": 0, "seed": 0},
        {"dimensions": 2, "n_centroids": 2, "seed": -1},
        {"dimensions": 2, "n_centroids": 2, "seed": True},
        {"dimensions": 2, "n_centroids": 2, "seed": 1.5},
        {"dimensions": 2, "n_centroids": 10, "seed": 0, "samples": 5},
        {"dimensions": 2, "n_centroids": 2, "seed": 0, "iterations": -1},
    ],
)
def test_centroid_generation_rejects_invalid_arguments(kwargs):
    with pytest.raises(ValueError):
        generate_cvt_centroids(**kwargs)


# --- CVT archive -------------------------------------------------------------


def test_archive_places_program_in_nearest_centroid_and_replaces_by_score():
    archive = CVTArchive(SPACE, 12, seed=7)
    descriptors = {"speed": 9.0, "memory": 0.5, "depth": 3}
    first = archive.add(_program("p1", 0.4, descriptors))
    space = archive.descriptor_space
    point = space.normalize(space.validate(descriptors))
    expected = int(np.argmin(((archive.centroids - point) ** 2).sum(axis=1)))
    assert first["cell"] == expected == archive.cell_for(descriptors)
    assert first["admitted"] and first["reason"] == "empty_cell"
    assert first["descriptors"] == {"speed": 9.0, "memory": 0.5, "depth": 3.0}

    worse = archive.add(_program("p2", 0.1, descriptors))
    assert worse["reason"] == "not_improving_cell" and not worse["admitted"]
    better = archive.add(_program("p3", 0.9, descriptors))
    assert better["reason"] == "cell_replaced" and better["previous_occupant_id"] == "p1"
    assert archive.best().id == "p3"
    assert [p.id for p in archive.occupied_cells()] == ["p3"]
    assert archive.coverage() == pytest.approx(1 / 12)


def test_archive_selection_score_metadata_orders_replacement():
    archive = CVTArchive({"x": [0, 1]}, 2, seed=0)
    archive.add(_program("a", 0.9, [0.5], metadata={"selection_score": 0.1}))
    event = archive.add(_program("b", 0.2, [0.5], metadata={"selection_score": 0.5}))
    assert event["cell_replaced"] is True


@pytest.mark.parametrize(
    ("program", "reason"),
    [
        (_program("m", 0.5), "missing_descriptors"),
        (_program("u", 0.5, {"speed": 1.0, "memory": 0.0}), "missing_declared_descriptors"),
        (_program("o", 0.5, [11.0, 0.0, 1.0]), "descriptor_out_of_bounds"),
        (_program("t", 0.5, [1.0, "0", 1.0]), "invalid_descriptor_type"),
        (_program("v", 0.5, [1.0, 0.0, 1.0], evaluation={"is_valid": False}), "invalid_evaluation"),
    ],
)
def test_archive_rejects_without_admission(program, reason):
    archive = CVTArchive(SPACE, 8, seed=3)
    event = archive.add(program)
    assert event["reason"] == reason
    assert event["admitted"] is False and event["cell"] is None
    assert archive.occupied_cells() == []
    assert archive.insertion_cell(program.id) is None


def test_insertion_coordinates_never_drift_as_archive_grows():
    archive = CVTArchive(SPACE, 32, seed=11)
    centroids_before = archive.centroids.copy()
    digest_before = archive.centroid_digest
    rng = random.Random(2026)
    recorded: dict[str, tuple[int, dict]] = {}
    for index in range(300):
        descriptors = {
            "speed": rng.uniform(0.0, 10.0),
            "memory": rng.uniform(-1.0, 1.0),
            "depth": rng.randint(0, 4),
        }
        pid = f"p{index}"
        event = archive.add(_program(pid, rng.random(), descriptors))
        recorded[pid] = (event["cell"], event["descriptors"])
        # Every earlier program keeps its insertion-time cell and descriptors.
        if index % 50 == 0:
            for old_id, (cell, old_descriptors) in recorded.items():
                assert archive.insertion_cell(old_id) == cell
                assert archive.insertion_descriptors(old_id) == old_descriptors
                assert archive.cell_for(old_descriptors) == cell
    assert np.array_equal(archive.centroids, centroids_before)
    assert archive.centroid_digest == digest_before
    for program in archive.occupied_cells():
        assert archive.insertion_cell(program.id) == archive.cell_for(
            archive.insertion_descriptors(program.id)
        )
    assert archive.coverage() > 0.5


def test_archive_is_reproducible_under_seed():
    def build() -> CVTArchive:
        archive = CVTArchive(SPACE, 16, seed=42)
        rng = random.Random(0)
        for index in range(80):
            archive.add(
                _program(
                    f"p{index}",
                    rng.random(),
                    [rng.uniform(0, 10), rng.uniform(-1, 1), rng.randint(0, 4)],
                )
            )
        return archive

    a, b = build(), build()
    assert a.state_snapshot() == b.state_snapshot()
    assert [p.id for p in a.sample_diverse(5)] == [p.id for p in b.sample_diverse(5)]
    assert all(p.id != "p0" for p in a.sample_diverse(20, exclude_ids={"p0"}))


def test_snapshot_round_trip_and_mismatch_rejection():
    archive = CVTArchive(SPACE, 10, seed=4)
    programs = {}
    rng = random.Random(1)
    for index in range(30):
        program = _program(f"p{index}", rng.random(), [rng.uniform(0, 10), 0.0, 2])
        programs[program.id] = program
        archive.add(program)
    snapshot = archive.state_snapshot()
    assert snapshot["schema"] == CVT_ARCHIVE_SCHEMA
    restored = CVTArchive(SPACE, 10, seed=4)
    restored.restore_state_snapshot(snapshot, programs)
    assert restored.state_snapshot() == snapshot

    with pytest.raises(ValueError, match="centroids"):
        CVTArchive(SPACE, 10, seed=5).restore_state_snapshot(snapshot, programs)
    with pytest.raises(ValueError, match="descriptor_space"):
        CVTArchive({"speed": [0, 10]}, 10, seed=4).restore_state_snapshot(snapshot, programs)
    tampered = dict(snapshot, cells=[dict(snapshot["cells"][0], cell=99)])
    with pytest.raises(ValueError, match="out of range"):
        restored.restore_state_snapshot(tampered, programs)
    first = snapshot["cells"][0]
    wrong_cell = (first["cell"] + 1) % 10
    moved = dict(snapshot, cells=[dict(first, cell=wrong_cell)])
    with pytest.raises(ValueError, match="recorded cell"):
        restored.restore_state_snapshot(moved, programs)
    with pytest.raises(ValueError, match="unknown"):
        restored.restore_state_snapshot(snapshot, {})


def test_archive_axis_record_round_trip():
    axis = DescriptorAxis("speed", 0, 10)
    assert axis.to_dict() == {"name": "speed", "bounds": [0.0, 10.0]}


# --- MAP-Elites fallback stays intact ----------------------------------------


def test_default_map_elites_axes_are_unchanged():
    archive = MAPElites(bins=4)
    event = archive.add(_program("p", 0.5, {"x": 0.9}))
    assert set(event["descriptors"]) == {"performance", "complexity", "diversity"}
    assert archive.state_snapshot()["descriptor_axes"] == [
        "performance",
        "complexity",
        "diversity",
    ]


def test_map_elites_descriptor_axis_reads_evaluator_descriptors():
    archive = MAPElites(
        bins=4, descriptor_axes=["performance", "descriptor:x", "descriptor:y"]
    )
    event = archive.add(_program("p", 0.5, {"x": 0.9, "y": 0.1}))
    assert event["descriptors"]["descriptor:x"] == 0.9
    assert event["descriptors"]["descriptor:y"] == 0.1
    assert event["cell"] == [2, 3, 0]
    missing = archive.add(_program("q", 0.5))
    assert missing["descriptors"]["descriptor:x"] == 0.0


@pytest.mark.parametrize("axis", ["descriptor:", "descriptor:a.b", "descriptor:bad name"])
def test_map_elites_rejects_unsafe_descriptor_axes(axis):
    with pytest.raises(ValueError, match="unsupported"):
        MAPElites(descriptor_axes=["performance", "complexity", axis])


# --- evaluator contract -------------------------------------------------------


@pytest.fixture
def make_problem():
    created: list[Path] = []

    def _make(validate_src: str) -> Problem:
        root = Path(tempfile.mkdtemp(prefix="libreevolve-cvt-descriptors-"))
        created.append(root)
        (root / "validate.py").write_text(validate_src, encoding="utf-8")
        return Problem(
            name="cvt_descriptors",
            task_description="descriptor fixture",
            metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=root / "validate.py",
            initial_programs=[],
            problem_dir=root,
        )

    yield _make
    for root in created:
        shutil.rmtree(root, ignore_errors=True)


def _validator(descriptors_literal: str) -> str:
    return (
        "def evaluate(code):\n"
        f"    return {{'score': 0.75, 'is_valid': True, 'descriptors': {descriptors_literal}}}\n"
    )


def _evaluate(problem: Problem, descriptor_space=None):
    workspace = CandidateWorkspace.from_code("x = 1\n")
    return CascadeEvaluator(problem, descriptor_space=descriptor_space).evaluate(workspace, None)


def test_evaluator_records_validated_descriptors_and_cvt_admits_them(make_problem):
    problem = make_problem(_validator("{'speed': 7.5, 'memory': -0.5, 'depth': 2}"))
    result = _evaluate(problem, SPACE)
    assert result.is_valid is True
    assert result.metrics == {"score": 0.75, "is_valid": True}
    assert result.metadata["descriptors"] == {"speed": 7.5, "memory": -0.5, "depth": 2.0}

    program = Program(id="evaluated", code="x = 1\n", fitness=result.fitness, evaluation=result.to_dict())
    archive = CVTArchive(SPACE, 8, seed=0)
    event = archive.add(program)
    assert event["admitted"] is True
    assert event["descriptors"] == result.metadata["descriptors"]


def test_evaluator_accepts_positional_descriptor_vector(make_problem):
    problem = make_problem(_validator("[1.0, 0.0, 4]"))
    result = _evaluate(problem, SPACE)
    assert result.metadata["descriptors"] == {"speed": 1.0, "memory": 0.0, "depth": 4.0}


def test_evaluator_without_descriptors_is_unchanged(make_problem):
    problem = make_problem("def evaluate(code): return {'score': 0.5, 'is_valid': True}\n")
    result = _evaluate(problem, SPACE)
    assert result.is_valid is True
    assert "descriptors" not in result.metadata


@pytest.mark.parametrize(
    ("literal", "space", "reason"),
    [
        ("[1.0, 0.0, 4]", None, "undeclared_descriptors"),
        ("[11.0, 0.0, 4]", SPACE, "descriptor_out_of_bounds"),
        ("{'speed': 1.0, 'memory': 0.0}", SPACE, "missing_declared_descriptors"),
        ("{'speed': 1.0, 'memory': 0.0, 'depth': 1, 'x': 1}", SPACE, "undeclared_descriptors"),
        ("[1.0, True, 4]", SPACE, "invalid_descriptor_type"),
        ("'fast'", SPACE, "invalid_descriptors"),
    ],
)
def test_evaluator_rejects_invalid_descriptors_with_typed_reason(make_problem, literal, space, reason):
    problem = make_problem(_validator(literal))
    result = _evaluate(problem, space)
    assert result.is_valid is False
    assert result.error == "malformed_metrics"
    assert result.metadata["malformed_metrics"]["reason"] == reason


def test_split_evaluator_descriptors_maps_nonfinite_to_contract_error():
    space = DescriptorSpace.from_config(SPACE)
    with pytest.raises(EvaluateContractError) as caught:
        _split_evaluator_descriptors(
            {"score": 1.0, "is_valid": True, "descriptors": [math.nan, 0.0, 1.0]}, space
        )
    assert caught.value.reason == "nonfinite_descriptor"
    raw = {"score": 1.0, "is_valid": True}
    assert _split_evaluator_descriptors(raw, None) == (raw, None)


def test_evaluator_rejects_invalid_descriptor_space_declaration(make_problem):
    problem = make_problem(_validator("[1.0]"))
    with pytest.raises(ValueError):
        CascadeEvaluator(problem, descriptor_space={"a": [1.0, 0.0]})


def _two_cell_archive():
    archive = CVTArchive({"x": [0, 1]}, 2, seed=0)
    programs = [_program("left", 0.5, [0.0]), _program("right", 0.6, [1.0])]
    for program in programs:
        assert archive.add(program)["admitted"]
    assert archive.insertion_cell("left") != archive.insertion_cell("right")
    return archive, {p.id: p for p in programs}


def test_restore_rejects_duplicate_identity_atomically():
    archive, programs = _two_cell_archive()
    snapshot = archive.state_snapshot()
    corrupted = dict(snapshot, cells=[dict(row) for row in snapshot["cells"]])
    corrupted["cells"][1]["program_id"] = corrupted["cells"][0]["program_id"]
    with pytest.raises(ValueError, match="duplicat"):
        archive.restore_state_snapshot(corrupted, programs)
    assert archive.state_snapshot() == snapshot
    assert archive.coverage() == 1.0
    for row in snapshot["cells"]:
        assert archive.insertion_cell(row["program_id"]) == row["cell"]
        assert archive.insertion_descriptors(row["program_id"]) == row["descriptors"]


@pytest.mark.parametrize("bad_id", [None, 7, True, [], {}])
def test_restore_rejects_invalid_identity_atomically(bad_id):
    archive, programs = _two_cell_archive()
    snapshot = archive.state_snapshot()
    corrupted = dict(snapshot, cells=[dict(row) for row in snapshot["cells"]])
    corrupted["cells"][1]["program_id"] = bad_id
    with pytest.raises(ValueError, match="program_id"):
        archive.restore_state_snapshot(corrupted, programs)
    assert archive.state_snapshot() == snapshot
    assert archive.coverage() == 1.0
    for row in snapshot["cells"]:
        assert archive.insertion_cell(row["program_id"]) == row["cell"]
        assert archive.insertion_descriptors(row["program_id"]) == row["descriptors"]


def test_restore_rejects_mismatched_program_identity_atomically():
    archive, programs = _two_cell_archive()
    snapshot = archive.state_snapshot()
    programs[snapshot["cells"][1]["program_id"]] = _program("other", 0.9, [1.0])
    with pytest.raises(ValueError, match="program_id"):
        archive.restore_state_snapshot(snapshot, programs)
    assert archive.state_snapshot() == snapshot
    assert archive.coverage() == 1.0
    for row in snapshot["cells"]:
        assert archive.insertion_cell(row["program_id"]) == row["cell"]
        assert archive.insertion_descriptors(row["program_id"]) == row["descriptors"]


def test_duplicate_occupied_id_preserves_coordinates_and_diagnostics():
    archive = CVTArchive({"x": [0, 1]}, 2, seed=0)
    original = _program("same", 0.5, [0.0])
    archive.add(original)
    snapshot = archive.state_snapshot()
    original.evaluation["metadata"]["descriptors"] = [1.0]
    invalid = archive.add(_program("same", 0.9))
    assert invalid["reason"] == "missing_descriptors"
    event = archive.add(_program("same", 0.9, [1.0]))
    assert not event["admitted"]
    assert event["reason"] == "duplicate_program_id"
    assert archive.state_snapshot() == snapshot
    assert archive.insertion_cell("same") == snapshot["cells"][0]["cell"]
    assert archive.insertion_descriptors("same") == {"x": 0.0}
    same_cell = archive.add(_program("same", 0.9, [0.1]))
    assert not same_cell["admitted"]
    assert archive.state_snapshot() == snapshot
    replacement = _program("new", 0.9, [0.0])
    assert archive.add(replacement)["reason"] == "cell_replaced"
    restored = CVTArchive({"x": [0, 1]}, 2, seed=0)
    restored.restore_state_snapshot(archive.state_snapshot(), {"new": replacement})
    assert restored.state_snapshot() == archive.state_snapshot()
