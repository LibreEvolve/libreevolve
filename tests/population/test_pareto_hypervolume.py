"""Offline checks for normalized maximization hypervolume."""
import itertools
import json
import math
import random
from pathlib import Path

import pytest

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
    ArchiveEventReplayMismatchError,
)
from libreevolve.core.budget import RunBudget
from libreevolve.core.config import Config
from libreevolve.core.database import (
    ArchiveStateRestoreError,
    ProgramDatabase,
    validate_archive_state_snapshot,
)
from libreevolve.core.loop import _runtime_history_summary
from libreevolve.population.pareto import pareto_hypervolume
from libreevolve.population.program import Program


def inclusion_exclusion(points, reference):
    total = 0.0
    for size in range(1, len(points) + 1):
        for subset in itertools.combinations(points, size):
            volume = math.prod(
                max(0.0, min(point[i] for point in subset) - base)
                for i, base in enumerate(reference)
            )
            total += (-1) ** (size + 1) * volume
    return total


def test_examples_and_invariance():
    order = ["x", "y"]
    assert pareto_hypervolume([], order) == 0
    assert pareto_hypervolume([{"x": .5, "y": .5}], order) == .25
    points = [{"x": .8, "y": .4}, {"x": .4, "y": .8}]
    assert pareto_hypervolume(points, order) == pytest.approx(.48)
    assert pareto_hypervolume(points + [points[0], {"x": .2, "y": .2}], order) == pytest.approx(.48)
    assert pareto_hypervolume(points, order, [.2, .1]) == pytest.approx(.26)
    assert pareto_hypervolume([{"x": .1, "y": .8}], order, [.2, .1]) == 0
    assert pareto_hypervolume([{"x": .7}, {"x": .3}], ["x"], [.2]) == pytest.approx(.5)


def test_three_dimensions():
    points = [{"x": .8, "y": .4, "z": .6}, {"x": .4, "y": .8, "z": .5}]
    assert pareto_hypervolume(points, ["x", "y", "z"]) == pytest.approx(.272)
    assert pareto_hypervolume(points, ["z", "x", "y"], [.1, .2, .3]) == pytest.approx(.062)


def test_generated_against_independent_inclusion_exclusion():
    rng = random.Random(817)
    for dimensions in range(1, 6):
        order = [str(i) for i in range(dimensions)]
        for _ in range(20):
            points = [tuple(rng.random() for _ in order) for _ in range(rng.randrange(7))]
            reference = [rng.random() * .4 for _ in order]
            vectors = [dict(zip(order, point)) for point in points]
            assert pareto_hypervolume(vectors, order, reference) == pytest.approx(
                inclusion_exclusion(points, reference), abs=1e-12
            )


@pytest.mark.parametrize("vectors,order,reference", [
    ([], [], None),
    ([], ["x", "x"], None),
    ([], ["x"], []),
    ([], ["x"], [float("nan")]),
    ([], ["x"], [1.1]),
    ([{}], ["x"], None),
    ([{"x": .5, "y": .5}], ["x"], None),
    ([{"x": float("inf")}], ["x"], None),
    ([{"x": -.1}], ["x"], None),
    ([{"x": True}], ["x"], None),
])
def test_invalid_inputs(vectors, order, reference):
    with pytest.raises(ValueError):
        pareto_hypervolume(vectors, order, reference)


def test_expensive_input_rejected():
    order = [str(i) for i in range(8)]
    vectors = [{name: .5 for name in order} for _ in range(20)]
    with pytest.raises(ValueError, match="large|expensive"):
        pareto_hypervolume(vectors, order)


def _database(tmp_path, names=("x", "y")):
    config = Config(
        log_dir=str(tmp_path), problem_name="volume", n_islands=1,
        map_elites_bins=1, elite_archive_size=1,
    )
    schema = {
        "metrics": [
            {"name": name, "direction": "maximize", "primary": name == names[0],
             "bounds": [0.0, 1.0]}
            for name in names
        ],
        "primary_metric": names[0], "primary_bounds": [0.0, 1.0], "metric_count": len(names),
    }
    return ProgramDatabase(config, objective_schema=schema), config


def _log(db, name, generation, normalized, *, fitness=.5, failed=False):
    program = Program(
        id=name, code="x = 1\n", generation=generation, fitness=fitness,
        evaluation={"is_valid": True}, metrics=normalized,
        metadata={"normalized_metrics": normalized},
    )
    admission = db.admit(program)
    if failed:
        db.log_seed_failure(program, admission)
    db.log(program)
    return admission


def test_database_progress_tracks_generations_not_snapshot_calls(tmp_path):
    db, _ = _database(tmp_path)
    initial = db.archive_state_snapshot()
    assert initial["pareto_hypervolume"] == 0.0
    assert initial["pareto_hypervolume_history"] == []
    _log(db, "seed", 0, {"x": .8, "y": .4, "extra": .1}, fitness=.9)
    first = db.archive_state_snapshot()
    assert first["pareto_hypervolume"] == pytest.approx(.32)
    assert first["pareto_hypervolume_delta"] == pytest.approx(.32)
    _log(db, "tradeoff", 2, {"x": .4, "y": .8}, fitness=.4)
    _log(db, "same-generation", 2, {"x": .1, "y": .2})
    second = db.archive_state_snapshot()
    assert second["pareto_hypervolume"] == pytest.approx(.48)
    assert second["pareto_hypervolume_delta"] == pytest.approx(.16)
    assert db.archive_state_snapshot() == second
    admission = _log(db, "dominated", 3, {"x": .2, "y": .2})
    assert admission["reason"] == "not_improving_cell"
    _log(db, "partial", 4, {"x": 1.0})
    _log(db, "failed", 5, {"x": 1.0, "y": 1.0}, failed=True)
    final = db.archive_state_snapshot()
    assert final["pareto_hypervolume"] == pytest.approx(.48)
    assert final["pareto_hypervolume_delta"] == pytest.approx(0)
    rows = final["pareto_hypervolume_history"]
    assert [row["generation"] for row in rows] == [0, 2, 3]
    assert [row["hypervolume"] for row in rows] == pytest.approx([.32, .48, .48])
    assert [row["delta"] for row in rows] == pytest.approx([.32, .16, 0])
    assert db.replay_archive_events()["status"] == "verified"


def test_three_dimensional_manifest_restore_and_replay(tmp_path):
    names = ("x", "y", "z")
    db, config = _database(tmp_path, names)
    _log(db, "seed", 0, {"x": .8, "y": .4, "z": .6})
    _log(db, "next", 1, {"x": .4, "y": .8, "z": .5})
    _log(db, "failed", 2, dict.fromkeys(names, 1.0), failed=True)
    final = db.archive_state_snapshot()
    assert final["pareto_hypervolume"] == pytest.approx(.272)
    assert final["pareto_hypervolume_delta"] == pytest.approx(.08)
    rows = final["pareto_hypervolume_history"]
    run_dir = Path(config.log_dir) / config.problem_name
    summary = _runtime_history_summary(db, run_dir, RunBudget.from_config(config))
    db.update_manifest_runtime({"history": summary})
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    saved = manifest["runtime"]["history"]["archive_state"]
    assert saved == json.loads(json.dumps(final))
    assert validate_archive_state_snapshot(saved)["pareto_hypervolume_history"] == rows
    engine = ArchiveEventReplayEngine(config)
    assert engine.replay_run_dir(run_dir)["archive_state"] == saved

    saved["pareto_hypervolume_history"][1]["delta"] = 0.0
    with pytest.raises(ArchiveStateRestoreError, match="pareto_hypervolume"):
        validate_archive_state_snapshot(saved)
    db.update_manifest_runtime(manifest["runtime"])
    with pytest.raises(ArchiveEventReplayMismatchError, match="pareto_hypervolume_history"):
        engine.replay_run_dir(run_dir)
    saved["pareto_hypervolume_history"] = rows
    db.update_manifest_runtime(manifest["runtime"])
    (run_dir / "failure_history.jsonl").write_text("not JSON\n", encoding="utf-8")
    with pytest.raises(ArchiveEventReplayError) as error:
        engine.replay_run_dir(run_dir)
    assert error.value.code == "failure_history_unreadable"

    # Legacy snapshots only compare island state; they don't read failure rows.
    for key in list(saved):
        if key.startswith("pareto_hypervolume"):
            del saved[key]
    db.update_manifest_runtime(manifest["runtime"])
    assert ArchiveEventReplayEngine(config, metric_order=names).replay_run_dir(
        run_dir
    )["status"] == "verified"


@pytest.mark.parametrize("field,value", [
    pytest.param("direction", [], id="unhashable-direction"),
    pytest.param("weight", 10**400, id="overflowing-weight"),
])
def test_hypervolume_replay_rejects_invalid_manifest_metric(tmp_path, field, value):
    db, config = _database(tmp_path)
    db.update_manifest_runtime({"history": {"archive_state": db.archive_state_snapshot()}})
    run_dir = Path(config.log_dir) / config.problem_name
    path = run_dir / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["problem"]["objective_schema"]["metrics"][0][field] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ArchiveEventReplayError) as error:
        ArchiveEventReplayEngine(config).replay_run_dir(run_dir)
    assert error.value.code == "manifest_unreadable"


def test_single_objective_has_no_progress_fields(tmp_path):
    db, _ = _database(tmp_path, ("x",))
    _log(db, "one", 1, {"x": 1.0, "extra": 1.0})
    assert not any(key.startswith("pareto_hypervolume") for key in db.archive_state_snapshot())


def test_database_volume_limit_is_explicit_not_partial_or_zero(tmp_path):
    names = tuple("abcdefgh")
    db, _ = _database(tmp_path, names)
    for generation in range(7):  # 7 ** (8 - 2) exceeds the exact slicing budget.
        _log(db, f"point-{generation}", generation, dict.fromkeys(names, .5))
    state = db.archive_state_snapshot()
    assert state["pareto_hypervolume_error"] == "exact_calculation_limit_exceeded"
    for field in ("pareto_hypervolume", "pareto_hypervolume_delta", "pareto_hypervolume_history"):
        assert state[field] is None
    validate_archive_state_snapshot(state)
    assert db.replay_archive_events()["status"] == "verified"
