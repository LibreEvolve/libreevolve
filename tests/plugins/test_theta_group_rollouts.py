"""Offline tests for explicit parent-group rollout sampling."""

from __future__ import annotations

import pytest

from libreevolve.plugins.theta_group_rollouts import (
    GroupedRolloutError,
    generate_grouped_rollouts,
)


def test_samples_each_parent_in_stable_order_and_preserves_repeated_prompts():
    calls = []

    def rollout(parent_id, prompt, parent_index, rollout_index):
        calls.append((parent_id, prompt, parent_index, rollout_index))
        return f"{parent_id}:{rollout_index}"

    records = generate_grouped_rollouts(
        [("parent-a", "same prompt"), ("parent-b", "same prompt")],
        group_size=3,
        rollout=rollout,
    )

    assert calls == [
        (parent, "same prompt", parent_index, rollout_index)
        for parent_index, parent in enumerate(("parent-a", "parent-b"))
        for rollout_index in range(3)
    ]
    assert [(r.parent_id, r.prompt, r.result) for r in records] == [
        (parent, "same prompt", f"{parent}:{rollout_index}")
        for parent in ("parent-a", "parent-b")
        for rollout_index in range(3)
    ]
    assert len(calls) == 2 * 3


@pytest.mark.parametrize(
    "parents,group_size",
    [
        ([("a", "prompt"), ("a", "another")], 2),
        ([("a", "prompt")], 0),
        ([("a", "prompt")], -1),
        ([("a", "prompt")], True),
        ([("", "prompt")], 1),
        ([("a", 1)], 1),
    ],
)
def test_invalid_inputs_fail_before_any_callback(parents, group_size):
    called = []

    def tracked(*args):
        called.append(args)

    with pytest.raises((TypeError, ValueError)):
        generate_grouped_rollouts(parents, group_size=group_size, rollout=tracked)
    assert called == []


def test_invalid_callback_is_rejected_without_sampling():
    with pytest.raises(ValueError, match="rollout must be callable"):
        generate_grouped_rollouts([("parent", "prompt")], group_size=1, rollout=None)


def test_callback_failure_identifies_failed_parent_and_rollout_slot():
    def rollout(parent_id, prompt, parent_index, rollout_index):
        if parent_id == "parent-b" and rollout_index == 1:
            raise RuntimeError("fixture failure")
        return "ok"

    with pytest.raises(GroupedRolloutError) as exc_info:
        generate_grouped_rollouts(
            [("parent-a", "one"), ("parent-b", "two")],
            group_size=3,
            rollout=rollout,
        )
    assert exc_info.value.parent_id == "parent-b"
    assert exc_info.value.parent_index == 1
    assert exc_info.value.rollout_index == 1
    assert isinstance(exc_info.value.__cause__, RuntimeError)
