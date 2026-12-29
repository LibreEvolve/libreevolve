import pytest

from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program


def _program(code: str, *, fitness: float = 0.5, selection_score: float = 0.5) -> Program:
    return Program(
        code=code,
        fitness=fitness,
        evaluation={"is_valid": True},
        metadata={"selection_score": selection_score},
    )


def test_tied_scalar_cell_prefers_fewer_ast_nodes_in_both_arrival_orders():
    long = _program("def f(x):\n    result = x + 1\n    return result\n")
    short = _program("def f(x):\n    return x + 1\n")

    archive = MAPElites(bins=1, parsimony_tiebreaker=True)
    archive.add(long)
    event = archive.add(short)
    assert event["cell_replaced"] is True
    assert event["cell_replacement_reason"] == "parsimony_tiebreaker"
    assert archive._grid[(0, 0, 0)] is short

    archive = MAPElites(bins=1, parsimony_tiebreaker=True)
    archive.add(short)
    event = archive.add(long)
    assert event["cell_replaced"] is False
    assert archive._grid[(0, 0, 0)] is short


def test_tied_ast_count_prefers_fewer_effective_lines():
    long = _program("x = (1 +\n     2)\n")
    short = _program("x = 1 + 2\n")
    archive = MAPElites(bins=1, parsimony_tiebreaker=True)
    archive.add(long)

    event = archive.add(short)

    assert event["cell_replaced"] is True
    assert event["cell_replacement_reason"] == "parsimony_tiebreaker"
    assert archive._grid[(0, 0, 0)] is short


def test_shorter_candidate_with_worse_scalar_key_does_not_replace():
    archive = MAPElites(bins=1, parsimony_tiebreaker=True)
    incumbent = _program("def f(x):\n    return x + 1\n", fitness=0.8)
    shorter_but_worse = _program("x=1\n", fitness=0.7)
    archive.add(incumbent)

    event = archive.add(shorter_but_worse)

    assert event["cell_replaced"] is False
    assert archive._grid[(0, 0, 0)] is incumbent


def test_invalid_code_size_is_unavailable_and_incumbent_is_retained():
    archive = MAPElites(bins=1, parsimony_tiebreaker=True)
    incumbent = _program("x = 1\n")
    invalid = _program("def broken(:\n")
    archive.add(incumbent)

    event = archive.add(invalid)

    assert event["cell_replaced"] is False
    assert archive._grid[(0, 0, 0)] is incumbent


def test_snapshot_round_trip_records_and_checks_tiebreaker_setting():
    archive = MAPElites(bins=1, parsimony_tiebreaker=True)
    program = _program("x = 1\n")
    archive.add(program)
    snapshot = archive.state_snapshot()

    assert snapshot["parsimony_tiebreaker"] is True
    restored = MAPElites(bins=1, parsimony_tiebreaker=True)
    result = restored.restore_state_snapshot(snapshot, {program.id: program})
    assert result["status"] == "map_elites_state_restored"
    assert restored._grid[(0, 0, 0)] is program
    with pytest.raises(ValueError, match="parsimony_tiebreaker must match"):
        MAPElites(bins=1).restore_state_snapshot(snapshot, {program.id: program})


def test_old_snapshot_defaults_to_disabled_and_default_events_are_unchanged():
    archive = MAPElites(bins=1)
    first = _program("x = 1\n")
    second = _program("y = 2\n")
    first_event = archive.add(first)
    second_event = archive.add(second)
    snapshot = archive.state_snapshot()
    assert "parsimony_tiebreaker" not in snapshot

    restored = MAPElites(bins=1)
    restored.restore_state_snapshot(snapshot, {first.id: first, second.id: second})

    assert restored._parsimony_tiebreaker is False
    assert "parsimony_tiebreaker" not in first_event
    assert "parsimony_tiebreaker" not in second_event
    assert "parsimony_tiebreaker" not in MAPElites(bins=1).state_snapshot()
    assert first_event["cell_replacement_reason"] == "scalar_selection_key_improved"
    assert second_event["cell_replacement_reason"] == "not_improving_cell"
    with pytest.raises(ValueError, match="parsimony_tiebreaker must match"):
        MAPElites(bins=1, parsimony_tiebreaker=True).restore_state_snapshot(
            snapshot, {first.id: first, second.id: second}
        )
