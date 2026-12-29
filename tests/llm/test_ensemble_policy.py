"""Offline tests for reproducible ensemble selection and reward state.

Every backend here is a scripted fake: nothing calls a model provider, and a
fixture makes any socket connection attempt fail the test.
"""

from __future__ import annotations

import copy
import json
import socket

import pytest

from libreevolve.llm.ensemble import (
    MAX_SELECTION_SEED,
    REWARD_STATE_FINGERPRINT_SCHEMA,
    SELECTION_SEED_STATE_SCHEMA,
    SELECTION_SEED_TIE_BREAK_POLICY,
    LLMEnsemble,
    validate_scheduler_state_snapshot,
)

REWARDS = (0.0, 1.0, 0.25, 0.0, 0.5, 1.0, 0.0, 0.75)


class ScriptedBackend:
    """Fake backend that fails on the call numbers listed in ``fail_calls``."""

    def __init__(self, name: str, *, fail_calls: set[int] | None = None, always_fail: bool = False):
        self._name = name
        self.fail_calls = set(fail_calls or ())
        self.always_fail = always_fail
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    def generate(self, prompt: str, **kwargs) -> str:
        self.calls += 1
        if self.always_fail or self.calls in self.fail_calls:
            raise RuntimeError(f"scripted failure from {self._name}")
        return f"response {self.calls} from {self._name}"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("ensemble policy tests must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def make_backends(count: int = 4, **failures) -> list[ScriptedBackend]:
    backends = []
    for index in range(count):
        spec = failures.get(f"b{index}", {})
        backends.append(ScriptedBackend(f"fake-{index}", **spec))
    return backends


def make_ensemble(backends, **kwargs) -> LLMEnsemble:
    kwargs.setdefault("fallback", True)
    return LLMEnsemble(backends, **kwargs)


def drive(ensemble: LLMEnsemble, steps: int, *, start: int = 0, role: str = "mutation") -> list[object]:
    """Run ``steps`` generate/reward rounds and return the selected backends.

    Rewards depend only on the step index, so two runs given the same seed and
    the same reward sequence must make the same selections.
    """
    selections: list[object] = []
    for step in range(start, start + steps):
        try:
            _, idx = ensemble.generate(f"prompt {step}", role=role)
        except RuntimeError:
            selections.append("all_failed")
            continue
        selections.append(idx)
        if role in ("mutation",):
            ensemble.record_reward(idx, REWARDS[step % len(REWARDS)], ensemble.last_call["id"])
    return selections


def test_identical_seed_and_rewards_replay_identical_selections() -> None:
    first = make_ensemble(make_backends(), selection_seed=1234)
    second = make_ensemble(make_backends(), selection_seed=1234)

    selections_a = drive(first, 40)
    selections_b = drive(second, 40)

    assert selections_a == selections_b
    assert first.counts == second.counts
    assert first.wins == second.wins
    # role_accounting carries wall-clock latency telemetry; everything else matches.
    state_a = {k: v for k, v in first.scheduler_state.items() if k != "role_accounting"}
    state_b = {k: v for k, v in second.scheduler_state.items() if k != "role_accounting"}
    assert state_a == state_b
    assert first.reward_state_fingerprint == second.reward_state_fingerprint
    assert first.reward_state_fingerprint["schema"] == REWARD_STATE_FINGERPRINT_SCHEMA
    assert first.scheduler_state["selection_seed_state"]["draws"] > 0


def test_different_seeds_change_tie_breaks_but_each_seed_is_stable() -> None:
    by_seed = {seed: drive(make_ensemble(make_backends(), selection_seed=seed), 12) for seed in range(8)}

    assert len({tuple(selections) for selections in by_seed.values()}) > 1
    for seed, selections in by_seed.items():
        assert drive(make_ensemble(make_backends(), selection_seed=seed), 12) == selections


def test_unseeded_ensemble_keeps_first_index_tie_break_and_state_shape() -> None:
    ensemble = make_ensemble(make_backends())

    assert drive(ensemble, 4) == [0, 1, 2, 3]
    assert ensemble.selection_seed is None
    assert "selection_seed_state" not in ensemble.scheduler_state
    validate_scheduler_state_snapshot(ensemble.scheduler_state, 4)


def test_seeded_untried_arms_are_drawn_from_the_seed() -> None:
    ensemble = make_ensemble(make_backends(), selection_seed=7)

    first_round = drive(ensemble, 4)

    assert sorted(first_round) == [0, 1, 2, 3]
    state = ensemble.scheduler_state["selection_seed_state"]
    assert state == {
        "schema": SELECTION_SEED_STATE_SCHEMA,
        "policy": SELECTION_SEED_TIE_BREAK_POLICY,
        "seed": 7,
        "draws": 3,
    }


def test_snapshot_restore_resumes_identically_to_an_uninterrupted_run() -> None:
    uninterrupted = make_ensemble(make_backends(b2={"fail_calls": {3, 4}}), selection_seed=99)
    expected = drive(uninterrupted, 30)

    interrupted_backends = make_backends(b2={"fail_calls": {3, 4}})
    interrupted = make_ensemble(interrupted_backends, selection_seed=99)
    prefix = drive(interrupted, 13)
    snapshot = json.loads(json.dumps(interrupted.scheduler_state, allow_nan=False))
    fingerprint = interrupted.reward_state_fingerprint

    # The resumed process is configured without a seed; the snapshot carries it.
    resumed = make_ensemble(interrupted_backends)
    resumed.restore_scheduler_state(snapshot)

    assert resumed.selection_seed == 99
    assert resumed.reward_state_fingerprint == fingerprint
    suffix = drive(resumed, 17, start=13)
    assert prefix + suffix == expected
    assert resumed.counts == uninterrupted.counts
    assert resumed.wins == uninterrupted.wins
    assert resumed.reward_state_fingerprint == uninterrupted.reward_state_fingerprint


def test_quarantine_transitions_replay_and_survive_restore() -> None:
    def build(seed: int | None = 5) -> LLMEnsemble:
        return make_ensemble(
            make_backends(3, b1={"always_fail": True}, b2={"fail_calls": {2, 3, 4}}),
            selection_seed=seed,
            role_failure_quarantine_after={"mutation": 2},
        )

    first = build()
    second = build()
    selections_a = drive(first, 20)
    selections_b = drive(second, 20)

    assert selections_a == selections_b
    failure_state = first.scheduler_state["provider_failure_policy_state"]
    assert failure_state == second.scheduler_state["provider_failure_policy_state"]
    quarantined = {
        item["backend_idx"]
        for item in failure_state["roles"]["mutation"]["backends"]
        if item["quarantined"]
    }
    assert 1 in quarantined
    assert 1 not in selections_a[-5:]

    # Restore mid-run: quarantine state and the tie-break cursor carry over.
    partial = build()
    prefix = drive(partial, 9)
    restored = build(seed=None)
    restored.backends = partial.backends
    restored.restore_scheduler_state(copy.deepcopy(partial.scheduler_state))
    assert restored.reward_state_fingerprint == partial.reward_state_fingerprint
    assert prefix + drive(restored, 11, start=9) == selections_a


def test_throughput_depth_ties_replay_with_seed() -> None:
    metadata = [{"cost": 1.0, "latency": 1.0, "depth": 1.0} for _ in range(3)]

    def run(seed: int) -> list[object]:
        ensemble = make_ensemble(
            make_backends(3),
            strategy="throughput_depth",
            backend_metadata=copy.deepcopy(metadata),
            selection_seed=seed,
        )
        return drive(ensemble, 24)

    assert run(11) == run(11)
    assert len({tuple(run(seed)) for seed in range(6)}) > 1


def test_role_scoped_scheduler_state_replays_with_seed() -> None:
    def run() -> LLMEnsemble:
        ensemble = make_ensemble(
            make_backends(3),
            selection_seed=21,
            role_scheduler_scope="role_scoped",
        )
        drive(ensemble, 15)
        return ensemble

    first, second = run(), run()
    assert first.scheduler_state["role_scheduler_state"] == second.scheduler_state["role_scheduler_state"]
    assert first.reward_state_fingerprint == second.reward_state_fingerprint


@pytest.mark.parametrize("strategy", ["ucb1", "throughput_depth", "sliding_ucb"])
def test_role_scoped_exploration_diverges_on_equal_role_histories(strategy: str) -> None:
    ensemble = make_ensemble(
        make_backends(2),
        strategy=strategy,
        role_scheduler_scope="role_scoped",
        reward_accounted_roles=("mutation", "feedback"),
        role_explore_coeffs={"mutation": 1.2, "feedback": 0.3},
    )
    for role in ("mutation", "feedback"):
        for expected, reward in [(0, 1.0), (1, 0.75), (0, 1.0)]:
            _, idx = ensemble.generate("warm up", role=role)
            assert idx == expected
            call = ensemble.last_call
            assert call is not None
            ensemble.record_reward(idx, reward, call["id"])

    for role, expected, coefficient in [("mutation", 1, 1.2), ("feedback", 0, 0.3)]:
        _, idx = ensemble.generate("choose an arm", role=role)
        assert idx == expected
        call = ensemble.last_call
        assert call is not None
        assert call["scheduler_policy"]["explore_coeff"] == coefficient


@pytest.mark.parametrize("scope,expected", [("shared", 0), ("role_scoped", 1)])
def test_role_coefficient_respects_scope_and_reward_accounting(scope: str, expected: int) -> None:
    coefficients = {"feedback": 1.2}
    ensemble = make_ensemble(
        make_backends(2),
        explore_coeff=0.3,
        role_scheduler_scope=scope,
        role_explore_coeffs=coefficients,
    )
    coefficients["feedback"] = 0.0  # caller mutation must not change the policy
    for reward in (1.0, 0.75, 1.0):
        _, idx = ensemble.generate("warm up", role="mutation")
        call = ensemble.last_call
        assert call is not None
        ensemble.record_reward(idx, reward, call["id"])

    before = ensemble.reward_state_fingerprint
    for role, index, coefficient in [
        ("feedback", expected, 1.2 if scope == "role_scoped" else 0.3),
        ("feedback:review", 0, 0.3),
    ]:
        assert ensemble.generate("choose an arm", role=role)[1] == index
        call = ensemble.last_call
        assert call is not None
        assert call["scheduler_policy"]["explore_coeff"] == coefficient
        assert call["scheduler_accounting"] == "telemetry_only"
    assert ensemble.reward_state_fingerprint == before


@pytest.mark.parametrize(
    "value",
    [
        [],
        {1: 0.3},
        {"invalid role": 0.3},
        {"feedback": -1},
        {"feedback": True},
        {"feedback": "0.3"},
        {"feedback": float("nan")},
        {"feedback": float("inf")},
        {"feedback": 10**400},
    ],
)
def test_invalid_role_exploration_overrides_are_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="role_explore_coeffs"):
        make_ensemble(make_backends(), role_explore_coeffs=value)


def test_fingerprint_tracks_selection_state_not_call_ids() -> None:
    plain = make_ensemble(make_backends(), selection_seed=3)
    namespaced = make_ensemble(make_backends(), selection_seed=3)
    namespaced.set_call_id_namespace("run-b")

    drive(plain, 6)
    drive(namespaced, 6)
    assert plain.scheduler_state["rewarded_call_ids"] != namespaced.scheduler_state["rewarded_call_ids"]
    assert plain.reward_state_fingerprint == namespaced.reward_state_fingerprint

    before = plain.reward_state_fingerprint
    _, idx = plain.generate("one more")
    plain.record_reward(idx, 1.0, plain.last_call["id"])
    assert plain.reward_state_fingerprint != before


def test_fingerprint_distinguishes_seeds_and_unseeded_state() -> None:
    fingerprints = {
        make_ensemble(make_backends(), selection_seed=seed).reward_state_fingerprint["sha256"]
        for seed in (None, 0, 1)
    }
    assert len(fingerprints) == 3


@pytest.mark.parametrize("seed", [True, -1, MAX_SELECTION_SEED + 1, "42", 1.5])
def test_invalid_selection_seed_is_rejected(seed: object) -> None:
    with pytest.raises(ValueError, match="selection_seed"):
        make_ensemble(make_backends(), selection_seed=seed)


def _seed_state(**overrides) -> dict:
    state = {
        "schema": SELECTION_SEED_STATE_SCHEMA,
        "policy": SELECTION_SEED_TIE_BREAK_POLICY,
        "seed": 1,
        "draws": 0,
    }
    state.update(overrides)
    return state


@pytest.mark.parametrize(
    "seed_state",
    [
        "not-a-mapping",
        _seed_state(schema="libreevolve.ensemble_selection_seed_state.v0"),
        _seed_state(policy="first_index_tie_break_v1"),
        _seed_state(seed=None),
        _seed_state(seed=-3),
        _seed_state(seed=True),
        _seed_state(draws=-1),
        _seed_state(draws=1.0),
        {**_seed_state(), "extra": 1},
        {key: value for key, value in _seed_state().items() if key != "draws"},
    ],
)
def test_invalid_selection_seed_state_is_rejected(seed_state: object) -> None:
    ensemble = make_ensemble(make_backends(), selection_seed=1)
    state = ensemble.scheduler_state
    state["selection_seed_state"] = seed_state

    with pytest.raises(ValueError, match="selection_seed_state"):
        validate_scheduler_state_snapshot(state, 4)
    with pytest.raises(ValueError, match="selection_seed_state"):
        ensemble.restore_scheduler_state(state)
    assert ensemble.scheduler_state["selection_seed_state"] == _seed_state(seed=1)


def test_legacy_snapshot_without_seed_state_keeps_configured_seed() -> None:
    legacy_source = make_ensemble(make_backends())
    drive(legacy_source, 5)
    legacy = legacy_source.scheduler_state
    assert "selection_seed_state" not in legacy

    seeded = make_ensemble(make_backends(), selection_seed=8)
    seeded.restore_scheduler_state(legacy)

    assert seeded.selection_seed == 8
    assert seeded.counts == legacy_source.counts
    assert seeded.scheduler_state["selection_seed_state"]["seed"] == 8
