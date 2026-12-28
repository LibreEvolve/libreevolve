"""Discounted pending rewards retain pull order across serialized checkpoints."""

import copy
import json

import pytest

from libreevolve.llm import bandit_policies
from libreevolve.llm.bandit_policies import BanditPolicy


def make_policy(strategy="thompson"):
    return BanditPolicy(strategy, [{}, {}], seed=47, discount=0.5, sliding_window=2)


def choose(policy, owner):
    return policy.select(
        owner=owner,
        eligible=[0, 1],
        counts=[0, 0],
        wins=[0.0, 0.0],
        total=0,
        explore_coeff=1.0,
        tie_break=lambda choices: choices[0],
    )


@pytest.mark.parametrize("strategy", ["thompson", "sliding_ucb"])
def test_sorted_checkpoint_preserves_pending_age_and_replay(monkeypatch, strategy):
    monkeypatch.setattr(bandit_policies, "MAX_PENDING_DISCOUNTED_REWARDS", 3)
    original = make_policy(strategy)
    for owner, calls in (
        ("alpha", [(0, "z-old"), (1, "a-middle"), (0, "m-new")]),
        ("beta", [(1, "y-old"), (0, "b-middle"), (1, "n-new")]),
    ):
        for backend, call_id in calls:
            original.observe_pull(owner, backend, call_id)

    serialized = json.loads(json.dumps(original.selection_state(), sort_keys=True))
    restored = make_policy(strategy)
    restored.restore_selection_state(serialized)
    assert restored.fingerprint_payload() == original.fingerprint_payload()
    assert list(restored.owners["alpha"]["pending"]) == ["z-old", "a-middle", "m-new"]
    assert list(restored.owners["beta"]["pending"]) == ["y-old", "b-middle", "n-new"]

    for policy in (original, restored):
        policy.observe_pull("alpha", 1, "c-latest")
        policy.observe_pull("beta", 0, "d-latest")
        assert list(policy.owners["alpha"]["pending"]) == ["a-middle", "m-new", "c-latest"]
        assert list(policy.owners["beta"]["pending"]) == ["b-middle", "n-new", "d-latest"]
        policy.observe_reward(0, "z-old", 1.0)  # Evicted and outside the window.
        assert policy.owners["alpha"]["discounted_wins"] == [0.0, 0.0]
        policy.observe_reward(1, "a-middle", 0.8)
        policy.observe_reward(0, "b-middle", 0.4)
        assert policy.owners["alpha"]["discounted_wins"][1] == pytest.approx(0.2)
        assert policy.owners["beta"]["discounted_wins"][0] == pytest.approx(0.1)
    assert restored.fingerprint_payload() == original.fingerprint_payload()
    for owner in ("alpha", "beta"):
        assert [choose(restored, owner) for _ in range(10)] == [
            choose(original, owner) for _ in range(10)
        ]
    assert restored.fingerprint_payload() == original.fingerprint_payload()


def test_duplicate_pull_positions_rejected_without_changing_policy():
    policy = make_policy()
    policy.observe_pull("alpha", 0, "first")
    policy.observe_pull("alpha", 1, "second")
    policy.observe_pull("beta", 1, "other")  # Pull index 1 in another owner is valid.
    snapshot = policy.selection_state()
    restored = make_policy()
    restored.restore_selection_state(snapshot)
    assert restored.selection_state() == snapshot

    malformed = copy.deepcopy(snapshot)
    malformed["owners"]["alpha"]["pending"]["second"][1] = 1
    before = restored.selection_state()
    with pytest.raises(ValueError, match="pending.*pull"):
        restored.restore_selection_state(malformed)
    assert restored.selection_state() == before
