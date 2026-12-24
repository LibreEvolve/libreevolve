"""Pareto non-dominated fronts as the primary MAP-Elites cell replacement policy."""
import copy
import json

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.population.islands import IslandModel
from libreevolve.population.map_elites import (
    MAPElites,
    map_elites_objective_archive_readiness,
    validate_map_elites_objective_archive_policy,
)
from libreevolve.population.pareto import (
    ARCHIVE_REPLACEMENT_POLICIES,
    FrontMember,
    dominates,
    epsilon_box,
    insert_into_front,
    is_non_dominated_set,
)
from libreevolve.population.program import Program

METRICS = ["accuracy", "speed"]


def _po(code, accuracy, speed, score=None):
    score = (accuracy + speed) / 2 if score is None else score
    return Program(
        code=code,
        fitness=score,
        evaluation={"is_valid": True},
        metadata={
            "selection_score": score,
            "normalized_metrics": {"accuracy": accuracy, "speed": speed},
        },
    )


def _pareto(**kwargs):
    kwargs.setdefault("bins", 1)
    kwargs.setdefault("metric_order", METRICS)
    kwargs.setdefault("archive_replacement_policy", "pareto_front")
    return MAPElites(**kwargs)


def _vectors(programs):
    return [program.metadata["normalized_metrics"] for program in programs]


# --- configuration -------------------------------------------------------


def test_config_accepts_all_replacement_policies(tmp_path):
    assert ARCHIVE_REPLACEMENT_POLICIES == ("scalar", "pareto_front", "lexicographic")
    for policy in ARCHIVE_REPLACEMENT_POLICIES:
        config = Config(
            log_dir=str(tmp_path),
            problem_name="t",
            archive_replacement_policy=policy,
        )
        config.validate()
        assert config.archive_replacement_policy == policy
    assert Config().archive_replacement_policy == "scalar"


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"archive_replacement_policy": "nsga2"}, "archive_replacement_policy"),
        ({"archive_replacement_policy": None}, "archive_replacement_policy"),
        ({"pareto_cell_front_size": 0}, "pareto_cell_front_size"),
        ({"pareto_cell_front_size": True}, "pareto_cell_front_size"),
        ({"pareto_epsilon": -0.1}, "pareto_epsilon"),
        ({"pareto_epsilon": 1.0}, "pareto_epsilon"),
        ({"pareto_epsilon": float("nan")}, "pareto_epsilon"),
    ],
)
def test_config_rejects_invalid_replacement_settings(tmp_path, overrides, match):
    with pytest.raises(ConfigError, match=match):
        Config(log_dir=str(tmp_path), problem_name="t", **overrides)


def test_non_scalar_policy_requires_declared_objectives():
    with pytest.raises(ValueError, match="requires a declared objective metric_order"):
        MAPElites(archive_replacement_policy="pareto_front")
    with pytest.raises(ValueError, match="requires a declared objective metric_order"):
        MAPElites(archive_replacement_policy="lexicographic")
    with pytest.raises(ValueError, match="archive_replacement_policy"):
        MAPElites(metric_order=METRICS, archive_replacement_policy="random")


def test_island_model_applies_configured_policy():
    config = Config(
        n_islands=2,
        archive_replacement_policy="pareto_front",
        pareto_cell_front_size=3,
        pareto_epsilon=0.05,
    )
    model = IslandModel(config, metric_order=METRICS)
    for island in model.islands:
        assert island._replacement_policy == "pareto_front"
        assert island._cell_front_size == 3
        assert island._pareto_epsilon == 0.05


# --- per-cell Pareto fronts ---------------------------------------------


def test_cell_keeps_non_dominated_tradeoffs():
    archive = _pareto()
    accurate = _po("accurate", 0.9, 0.2)
    fast = _po("fast", 0.2, 0.9)

    first = archive.add(accurate)
    second = archive.add(fast)

    assert first["reason"] == "empty_cell"
    assert second["entered_cell"] is True
    assert second["cell_replaced"] is False
    assert second["reason"] == "pareto_front_tradeoff"
    assert second["cell_replacement_reason"] == "pareto_non_dominated"
    assert second["sampling_eligible"] is True
    front = archive.cell_front((0, 0, 0))
    assert {p.id for p in front} == {accurate.id, fast.id}
    assert second["cell_front_size"] == 2
    assert is_non_dominated_set(_vectors(front), METRICS)
    # Representative is the best scalar selection key among the front.
    assert archive.occupied_cells() == [front[0]]


def test_dominated_candidate_rejected_with_pareto_dominated_reason():
    archive = _pareto(elite_archive_size=1)
    strong = _po("strong", 0.8, 0.8)
    weak = _po("weak", 0.7, 0.6)
    archive.add(strong)

    event = archive.add(weak)

    assert event["reason"] == "pareto_dominated"
    assert event["cell_replacement_reason"] == "pareto_dominated"
    assert event["pareto_cell_detail"] == "dominated_objective_vector"
    assert event["entered_cell"] is False
    assert event["sampling_eligible"] is False
    assert event["admitted"] is False
    assert [p.id for p in archive.cell_front((0, 0, 0))] == [strong.id]


def test_dominated_reason_is_primary_even_if_elite_retains_candidate():
    archive = _pareto(elite_archive_size=10)
    archive.add(_po("strong", 0.8, 0.8))

    event = archive.add(_po("weak", 0.7, 0.6))

    assert event["reason"] == "pareto_dominated"
    assert event["entered_elite"] is True
    assert event["admitted"] is True  # retained by the secondary elite archive
    assert event["sampling_eligible"] is False


def test_dominating_candidate_replaces_dominated_members():
    archive = _pareto()
    a = _po("a", 0.6, 0.3)
    b = _po("b", 0.3, 0.6)
    c = _po("c", 0.9, 0.1)
    for program in (a, b, c):
        archive.add(program)

    event = archive.add(_po("d", 0.7, 0.7))

    assert event["reason"] == "cell_replaced"
    assert event["cell_replaced"] is True
    assert event["cell_front_replaced_ids"] == sorted([a.id, b.id])
    assert {p.id for p in archive.cell_front((0, 0, 0))} == {c.id, event["program_id"]}


def test_cell_front_is_bounded_by_crowding_distance():
    archive = _pareto(pareto_cell_front_size=3)
    points = [(0.0, 1.0), (1.0, 0.0), (0.5, 0.5), (0.45, 0.55), (0.2, 0.8)]
    events = [archive.add(_po(f"p{i}", a, s)) for i, (a, s) in enumerate(points)]

    front = archive.cell_front((0, 0, 0))
    assert len(front) == 3
    assert is_non_dominated_set(_vectors(front), METRICS)
    # Extremes have infinite crowding distance and always survive trimming.
    kept = {tuple(v.values()) for v in _vectors(front)}
    assert {(0.0, 1.0), (1.0, 0.0)} <= kept
    assert all(event["cell_front_size"] <= 3 for event in events)
    trimmed = [e for e in events if e["cell_replacement_reason"] == "pareto_front_bound_trimmed"]
    replaced = [e for e in events if e["cell_front_replaced_ids"]]
    assert trimmed or replaced


def test_epsilon_box_dominance_bounds_front():
    archive = _pareto(pareto_epsilon=0.25, pareto_cell_front_size=50)
    for index in range(40):
        accuracy = index / 39
        archive.add(_po(f"line{index}", accuracy, 1.0 - accuracy))

    front = archive.cell_front((0, 0, 0))
    boxes = [epsilon_box(v, METRICS, 0.25) for v in _vectors(front)]
    assert len(boxes) == len(set(boxes))  # at most one member per epsilon box
    assert len(front) <= 5  # (1 / epsilon) + 1 boxes on the anti-diagonal
    assert is_non_dominated_set(_vectors(front), METRICS)


def test_epsilon_box_rejections_report_pareto_dominated():
    archive = _pareto(pareto_epsilon=0.5)
    archive.add(_po("box_leader", 0.9, 0.9))
    same_box = archive.add(_po("same_box", 0.95, 0.6))  # same box, farther corner

    assert same_box["reason"] == "pareto_dominated"
    assert same_box["pareto_cell_detail"] == "epsilon_box_occupied_by_closer_member"
    closer = archive.add(_po("closer", 0.98, 0.97))  # same box, nearer the corner
    assert closer["reason"] == "cell_replaced"
    assert [p.id for p in archive.cell_front((0, 0, 0))] == [closer["program_id"]]


def test_epsilon_box_dominated_candidate_rejected():
    archive = _pareto(pareto_epsilon=0.5)
    archive.add(_po("upper", 0.6, 0.6))  # box (1, 1)

    event = archive.add(_po("lower", 0.45, 0.9))  # box (0, 1), not Pareto-dominated

    assert event["reason"] == "pareto_dominated"
    assert event["pareto_cell_detail"] == "epsilon_box_dominated"


def test_incomplete_objective_vector_cannot_enter_pareto_cell():
    archive = _pareto(elite_archive_size=1)
    archive.add(_po("full", 0.5, 0.5))
    partial = Program(
        code="partial",
        fitness=0.1,
        evaluation={"is_valid": True},
        metadata={"selection_score": 0.1, "normalized_metrics": {"accuracy": 1.0}},
    )

    event = archive.add(partial)

    assert event["entered_cell"] is False
    assert event["cell_replacement_reason"] == "incomplete_objective_vector"
    assert event["reason"] == "not_improving_cell"


def test_sample_diverse_draws_from_every_front_member():
    archive = _pareto()
    programs = [_po("a", 0.9, 0.1), _po("b", 0.1, 0.9), _po("c", 0.5, 0.5)]
    for program in programs:
        archive.add(program)

    sampled = archive.sample_diverse(10)

    assert {p.id for p in sampled} == {p.id for p in programs}


# --- lexicographic -------------------------------------------------------


def test_lexicographic_policy_orders_by_declared_metric_order():
    archive = MAPElites(
        bins=1,
        metric_order=METRICS,
        archive_replacement_policy="lexicographic",
    )
    archive.add(_po("fast", 0.5, 0.9, score=0.9))
    better_first_metric = archive.add(_po("accurate", 0.6, 0.1, score=0.1))
    worse_first_metric = archive.add(_po("worse", 0.55, 1.0, score=1.0))

    assert better_first_metric["reason"] == "cell_replaced"
    assert better_first_metric["cell_replacement_reason"] == "lexicographic_objective_improved"
    assert worse_first_metric["entered_cell"] is False
    assert worse_first_metric["cell_replacement_reason"] == "not_improving_lexicographic_cell"
    assert archive.cell_front((0, 0, 0))[0].metadata["normalized_metrics"]["accuracy"] == 0.6


# --- scalar backward compatibility --------------------------------------


def test_scalar_policy_is_default_and_unchanged():
    archive = MAPElites(bins=1, elite_archive_size=1, metric_order=METRICS)
    archive.add(_po("strong", 0.8, 0.8))

    event = archive.add(_po("tradeoff", 0.1, 0.95, score=0.1))

    assert event["archive_replacement_policy"] == "scalar"
    assert event["reason"] in {"not_improving_cell", "pareto_frontier_only", "metric_cell_only"}
    assert event["entered_cell"] is False
    snapshot = archive.state_snapshot()
    assert "cell_pareto_fronts" not in snapshot
    assert "archive_replacement" not in snapshot
    assert snapshot["objective_archive_policy"]["readiness"] == (
        map_elites_objective_archive_readiness()
    )


# --- serialization and restore ------------------------------------------


# Bin by accuracy so cells split at 0.5; the other two axes stay in bin 0.
AXES = ["metric:accuracy", "complexity", "candidate_metadata:unused_axis"]


def _populated_pareto_archive():
    archive = _pareto(
        bins=2, descriptor_axes=AXES, pareto_cell_front_size=4, elite_archive_size=3
    )
    programs = [
        _po("a", 0.9, 0.1),
        _po("c", 0.6, 0.5),
        _po("f", 0.7, 0.3),
        _po("d", 0.55, 0.2),  # dominated by c
        _po("b", 0.1, 0.9),
        _po("g", 0.3, 0.6),
        _po("h", 0.2, 0.2),  # dominated by g
    ]
    for program in programs:
        archive.add(program)
    return archive, {program.id: program for program in programs}


def test_snapshot_round_trip_preserves_full_multi_objective_fronts():
    source, programs_by_id = _populated_pareto_archive()
    snapshot = json.loads(json.dumps(source.state_snapshot()))

    assert snapshot["archive_replacement"]["policy"] == "pareto_front"
    total_members = sum(len(record["members"]) for record in snapshot["cell_pareto_fronts"])
    assert total_members > len(snapshot["cells"])  # fronts hold more than one program
    for record in snapshot["cell_pareto_fronts"]:
        vectors = [member["objective_vector"] for member in record["members"]]
        assert is_non_dominated_set(vectors, METRICS)

    assert len(snapshot["cells"]) == 2
    assert total_members == 5
    restored = _pareto(
        bins=2, descriptor_axes=AXES, pareto_cell_front_size=4, elite_archive_size=3
    )
    result = restored.restore_state_snapshot(snapshot, programs_by_id)

    assert result["archive_replacement_policy"] == "pareto_front"
    assert result["cell_front_member_count"] == total_members
    assert restored.state_snapshot() == source.state_snapshot()
    for cell in source._cell_fronts:
        assert [p.id for p in restored.cell_front(cell)] == [
            p.id for p in source.cell_front(cell)
        ]
    # Restored archives keep making the same replacement decisions.
    probe = _po("probe", 0.3, 0.3)
    assert restored.add(copy.deepcopy(probe))["reason"] == source.add(
        copy.deepcopy(probe)
    )["reason"]


def test_pareto_policy_snapshot_reports_primary_readiness():
    source, _ = _populated_pareto_archive()
    policy = source.state_snapshot()["objective_archive_policy"]

    validation = validate_map_elites_objective_archive_policy(
        policy, metric_order=METRICS, elite_archive_size=3
    )

    assert validation.ok is True
    assert validation.primary_pareto_replacement_ready is True
    assert policy["readiness"]["primary_pareto_archive_replacement"] is True
    assert policy["readiness"]["frontier_dominance_cell_replacement"] is True
    assert "primary_pareto_archive_replacement" not in policy["readiness"]["remaining_gap"]
    assert policy["readiness"]["durable_cross_run_metric_database"] is False


def test_pareto_readiness_without_pareto_policy_is_overclaim():
    archive = MAPElites(metric_order=METRICS)
    policy = archive.state_snapshot()["objective_archive_policy"]
    policy["readiness"] = map_elites_objective_archive_readiness("pareto_front")

    validation = validate_map_elites_objective_archive_policy(policy)
    codes = {issue.code for issue in validation.issues}

    assert validation.primary_pareto_replacement_ready is False
    assert "primary_pareto_archive_replacement_overclaim" in codes


def _restore(snapshot, programs_by_id, **kwargs):
    kwargs.setdefault("bins", 2)
    kwargs.setdefault("descriptor_axes", AXES)
    kwargs.setdefault("pareto_cell_front_size", 4)
    kwargs.setdefault("elite_archive_size", 3)
    return _pareto(**kwargs).restore_state_snapshot(snapshot, programs_by_id)


def test_restore_rejects_policy_mismatch():
    source, programs_by_id = _populated_pareto_archive()
    snapshot = source.state_snapshot()

    with pytest.raises(ValueError, match="must match archive"):
        _restore(snapshot, programs_by_id, archive_replacement_policy="lexicographic")
    with pytest.raises(ValueError, match="cell_pareto_fronts requires pareto_front"):
        scalar = MAPElites(
            bins=2, descriptor_axes=AXES, elite_archive_size=3, metric_order=METRICS
        )
        trimmed = dict(snapshot)
        del trimmed["archive_replacement"]
        trimmed["objective_archive_policy"] = scalar.state_snapshot()[
            "objective_archive_policy"
        ]
        scalar.restore_state_snapshot(trimmed, programs_by_id)
    with pytest.raises(ValueError, match="epsilon must match"):
        _restore(snapshot, programs_by_id, pareto_epsilon=0.1)


def test_restore_rejects_scalar_snapshot_for_pareto_archive():
    scalar = MAPElites(
        bins=2, descriptor_axes=AXES, elite_archive_size=3, metric_order=METRICS
    )
    program = _po("a", 0.5, 0.5)
    scalar.add(program)

    with pytest.raises(ValueError, match="cell_replacement_policy must match archive_replacement_policy"):
        _restore(scalar.state_snapshot(), {program.id: program})


def test_restore_rejects_dominated_or_oversized_fronts():
    source, programs_by_id = _populated_pareto_archive()
    snapshot = source.state_snapshot()
    record = next(r for r in snapshot["cell_pareto_fronts"] if len(r["members"]) > 1)

    dominated = copy.deepcopy(snapshot)
    target = next(
        r for r in dominated["cell_pareto_fronts"] if r["cell"] == record["cell"]
    )
    target["members"][1]["objective_vector"] = {"accuracy": 0.0, "speed": 0.0}
    with pytest.raises(ValueError, match="dominated member"):
        _restore(dominated, programs_by_id)

    with pytest.raises(ValueError, match="cell_front_size must match archive"):
        _restore(snapshot, programs_by_id, pareto_cell_front_size=1)
    oversized = copy.deepcopy(snapshot)
    oversized["archive_replacement"]["cell_front_size"] = 1
    with pytest.raises(ValueError, match="exceeds cell_front_size"):
        _restore(oversized, programs_by_id, pareto_cell_front_size=1)


def test_restore_rejects_vector_drift_and_missing_programs():
    source, programs_by_id = _populated_pareto_archive()
    snapshot = source.state_snapshot()
    member = snapshot["cell_pareto_fronts"][0]["members"][-1]

    drifted = copy.deepcopy(programs_by_id)
    drifted[member["program_id"]] = copy.deepcopy(drifted[member["program_id"]])
    drifted[member["program_id"]].metadata["normalized_metrics"] = {
        "accuracy": 0.01,
        "speed": 0.01,
    }
    with pytest.raises(ValueError, match="objective_vector does not match"):
        _restore(snapshot, drifted)

    missing = {k: v for k, v in programs_by_id.items() if k != member["program_id"]}
    with pytest.raises(ValueError, match="missing program id"):
        _restore(snapshot, missing)


def test_restore_requires_fronts_to_cover_occupied_cells():
    source, programs_by_id = _populated_pareto_archive()
    snapshot = source.state_snapshot()
    snapshot["cell_pareto_fronts"] = snapshot["cell_pareto_fronts"][1:]

    with pytest.raises(ValueError, match="cover every occupied cell"):
        _restore(snapshot, programs_by_id)


def test_island_snapshot_round_trip_with_pareto_policy():
    config = Config(n_islands=2, archive_replacement_policy="pareto_front")
    source = IslandModel(config, metric_order=METRICS)
    programs = [_po(f"p{i}", i / 5, 1 - i / 5) for i in range(6)]
    for program in programs:
        source.add(program)
    snapshot = json.loads(json.dumps(source.state_snapshot()))

    restored = IslandModel(config, metric_order=METRICS)
    restored.restore_archive_state(snapshot, {p.id: p for p in programs})

    for left, right in zip(source.islands, restored.islands):
        assert [p.id for p in right.cell_front_archive()] == [
            p.id for p in left.cell_front_archive()
        ]
    retained = {p.id for p in restored._retained_programs()}
    assert {p.id for i in restored.islands for p in i.cell_front_archive()} <= retained


# --- pure helpers --------------------------------------------------------


def test_insert_into_front_helpers():
    def member(name, a, s):
        return FrontMember(name, name, {"accuracy": a, "speed": s})

    assert dominates({"accuracy": 1, "speed": 1}, {"accuracy": 1, "speed": 0}, METRICS)
    assert not dominates({"accuracy": 1, "speed": 0}, {"accuracy": 1, "speed": 0}, METRICS)
    result = insert_into_front(
        [member("a", 0.2, 0.8)],
        member("b", 0.8, 0.2),
        METRICS,
        bound=2,
        tiebreak=lambda item: (0.0,),
    )
    assert result.retained is True
    assert [m.item_id for m in result.members] == ["b", "a"]
    with pytest.raises(ValueError):
        epsilon_box({"accuracy": 0.5, "speed": 0.5}, METRICS, 0.0)
