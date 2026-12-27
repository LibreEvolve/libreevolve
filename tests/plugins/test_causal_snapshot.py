"""Offline snapshot replay and validation tests."""

import copy
import json

import pytest

from libreevolve.plugins.causal import CausalPlugin
from libreevolve.population.program import Program


def evaluate(plugin, i):
    payloads = ["for x in xs: pass", "dict()", "sorted(xs)", "123", "def f(): pass", None]
    program = Program(code="not stored", metadata={"diff": payloads[i % len(payloads)], "mutation_mode": "full"})
    plugin.on_evaluated(program, (i % 7) / 10)


def test_pruned_snapshot_replays_and_is_detached():
    original = CausalPlugin(history_limit=3)
    for i in range(18):
        evaluate(original, i)
    snapshot = original.state_snapshot()
    assert snapshot["total_evaluations"] == 18
    assert snapshot["dropped_history_entries"] == 15
    assert "for x in xs" not in json.dumps(snapshot)
    restored = CausalPlugin()
    restored.restore_from_snapshot(json.loads(json.dumps(snapshot)))
    assert restored.state_snapshot() == snapshot
    detached = copy.deepcopy(snapshot)
    restored.restore_from_snapshot(detached)
    detached["history"][0]["factors"].append("bad")
    assert restored.state_snapshot() == snapshot
    for i in range(18, 30):
        assert original._ucb1_factor() == restored._ucb1_factor()
        assert original.build_extra_context(None, []) == restored.build_extra_context(None, [])
        evaluate(original, i)
        evaluate(restored, i)
    assert original.state_snapshot() == restored.state_snapshot()
    snapshot["history"][0]["factors"].append("bad")
    assert original.state_snapshot() == restored.state_snapshot()


def test_no_arbitrary_baseline_text_in_snapshot():
    plugin = CausalPlugin()
    evidence_marker = "held-out evidence raw mutation"
    plugin.on_evaluated(Program(code=evidence_marker, metadata={"diff": evidence_marker, "causal_reward_baseline": {"score": 0.1, "source": evidence_marker, "parent_id": evidence_marker}}), 0.5)
    snapshot = plugin.state_snapshot()
    assert evidence_marker not in json.dumps(snapshot)
    CausalPlugin().restore_from_snapshot(snapshot)


@pytest.mark.parametrize("change", [
    lambda s: s.update(version=2),
    lambda s: s.update(total_evaluations=True),
    lambda s: s.update(total_evaluations=0),
    lambda s: s.update(history_limit=0),
    lambda s: s.update(dropped_history_entries=-1),
    lambda s: s["factor_counts"].update(constants=-1),
    lambda s: s["factor_counts"].update(unknown=1),
    lambda s: s["factor_rewards"].update(constants=float("nan")),
    lambda s: s["history"][0].update(factors=["unknown"]),
    lambda s: s["history"][0].update(factors=[]),
    lambda s: s["history"][0].update(baseline_score=float("inf")),
    lambda s: s["history"][0].update(baseline_source="arbitrary private evidence"),
    lambda s: s["history"][0].update(baseline_parent_id="private evidence"),
    lambda s: s["history"][0].update(delta=999),
    lambda s: s["history"][0].update(raw_mutation="private evidence"),
])
def test_invalid_snapshot_is_atomic(change):
    source = CausalPlugin(history_limit=2)
    for i in range(5):
        evaluate(source, i)
    invalid = copy.deepcopy(source.state_snapshot())
    change(invalid)
    target = CausalPlugin(history_limit=4)
    evaluate(target, 1)
    before = target.state_snapshot()
    with pytest.raises(ValueError):
        target.restore_from_snapshot(invalid)
    assert target.state_snapshot() == before


@pytest.mark.parametrize("invalid", [None, [], {}, {"version": 1}, "bad"])
def test_rejects_invalid_snapshot_envelopes(invalid):
    plugin = CausalPlugin()
    evaluate(plugin, 0)
    before = plugin.state_snapshot()
    with pytest.raises(ValueError):
        plugin.restore_from_snapshot(invalid)
    assert plugin.state_snapshot() == before
