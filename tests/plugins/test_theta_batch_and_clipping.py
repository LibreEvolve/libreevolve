"""Offline tests for rollout grouping and reward clipping telemetry."""

import copy
from types import SimpleNamespace

import pytest

from libreevolve.plugins.ttt_rl import TTTRLPlugin, format_training_examples


def candidate(parent="a", prompt="same", **metadata):
    return SimpleNamespace(
        id="child", parent_id=parent, generation=1, evaluation={},
        metadata={"prompt": prompt, "diff": "response", **metadata},
    )


def test_interleaved_parents_repeated_groups_and_incomplete_tails():
    plugin = TTTRLPlugin(opt_in=True, group_size=2)
    for parent, reward in [("a", 1), ("b", 10), ("a", 3), ("b", 14),
                           ("a", 5), ("b", 7), ("a", 5), ("a", 9)]:
        plugin.on_evaluated(candidate(parent), reward)
    records = plugin.get_trajectories()
    snapshot = copy.deepcopy(records)
    examples = plugin.training_examples()
    assert [e["advantage"] for e in examples] == [-1, -1, 1, 1, 0, 0, 0, 0]
    assert [e["group_size"] for e in examples] == [2, 2, 2, 2, 2, 1, 2, 1]
    assert [e["sequence"] for e in examples] == list(range(1, 9))
    keys = [e["group_key"] for e in examples]
    assert keys[0] == keys[2] and keys[1] == keys[3] and keys[4] == keys[6]
    assert len({keys[0], keys[1], keys[4], keys[5], keys[7]}) == 5
    assert all(e["advantage_policy"] == "group_relative_by_prompt_sha256_parent_batch"
               for e in examples)
    assert plugin.run_artifacts_metadata()["advantage_policy"] == examples[0]["advantage_policy"]
    assert records == snapshot
    assert format_training_examples(records, group_size=2) == examples
    # The unset mode preserves the previous digest-only grouping across parents.
    unsized = format_training_examples(records)
    assert all(e["group_size"] == 8 for e in unsized)
    assert all(e["group_key"] == records[0]["prompt_sha256"] for e in unsized)
    assert all(e["advantage_policy"] == "group_relative_by_prompt_sha256" for e in unsized)
    assert TTTRLPlugin(opt_in=True).run_artifacts_metadata()["advantage_policy"] == unsized[0]["advantage_policy"]


def test_fractional_ties_have_zero_advantage_in_sized_groups():
    plugin = TTTRLPlugin(opt_in=True, group_size=3)
    for reward in (0.1, 0.1, 0.1, 0.9):
        plugin.on_evaluated(candidate(), reward)
    assert [e["advantage"] for e in plugin.training_examples()] == [0.0] * 4


def test_parent_and_digest_both_define_groups_and_invalid_records_do_not_count():
    plugin = TTTRLPlugin(opt_in=True)
    for parent, prompt, reward in [(None, "x", 1), (None, "y", 10),
                                    (None, "x", 3), ("p", "x", 7)]:
        plugin.on_evaluated(candidate(parent, prompt), reward)
    records = plugin.get_trajectories()
    records.insert(1, {"schema": "invalid"})
    examples = format_training_examples(iter(records), group_size=2)
    assert [e["advantage"] for e in examples] == [-1, 0, 1, 0]
    assert [e["group_size"] for e in examples] == [2, 1, 2, 1]
    keys = [e["group_key"] for e in examples]
    assert keys[0] == keys[2]
    assert len({keys[0], keys[1], keys[3]}) == 3


@pytest.mark.parametrize("size", [0, -1, True, False, 1.5, "2"])
def test_invalid_sizes_rejected(size):
    with pytest.raises(ValueError, match="group_size"):
        TTTRLPlugin(group_size=size)
    with pytest.raises(ValueError, match="group_size"):
        format_training_examples([], group_size=size)


def test_configured_group_size_applies_to_trainer_batch():
    calls = []
    plugin = TTTRLPlugin(opt_in=True, group_size=2, trainer=calls.append)
    for reward in (1, 3, 5, 9):
        plugin.on_evaluated(candidate(), reward)
    plugin.on_run_end(None)
    assert [e["advantage"] for e in calls[0]] == [-1, 1, -1, 1]


def test_clipped_fraction_uses_penalized_rewards_and_excludes_boundaries():
    plugin = TTTRLPlugin(opt_in=True, clip_min=-2, clip_max=3, max_trajectories=2)
    assert plugin.run_artifacts_metadata()["clipped_fraction"] == 0
    for score, penalty in [(-3, 0), (-2, 0), (3, 0), (4, 0), (4, 1), (-1, 2)]:
        plugin.on_evaluated(candidate(duplicate_work={"applied_penalty": penalty}), score)
    plugin.on_evaluated(candidate(prompt=""), -99)
    meta = plugin.run_artifacts_metadata()
    assert meta["collected_trajectories"] == 6
    assert meta["clipped_trajectories"] == 3
    assert meta["clipped_fraction"] == pytest.approx(0.5)
    assert [r["reward"] for r in plugin.get_trajectories()] == [3, -2]
    assert plugin.run_artifacts_metadata()["clipped_fraction"] == pytest.approx(0.5)
