from dataclasses import replace
from pathlib import Path

import pytest

from libreevolve.ttt.gym_contract import Evaluation, Gym, Proposal, Task
from libreevolve.ttt.reward_shaping import (
    EarlyRejectionCallbacks,
    RejectionReason,
    decide_proposal,
)


def setup(callback_overrides=None):
    calls = []
    task = Task("task-1", "instructions", ())
    gym = Gym("verifier-v1", lambda task, code: Evaluation(True, 1.0))
    parent = gym.reset(task, 1, "seed")
    proposal = Proposal(parent.episode, 1, parent, "solution: valid")

    def parse(task, code):
        calls.append(("parse", task.identity, code))
        if code == "parse":
            return None
        return "seed" if code == "unchanged" else code

    def unchanged(parent, parsed):
        calls.append(("unchanged", parent.code, parsed))
        return parsed == parent.code

    def has_solution(task, parsed):
        calls.append(("solution", task.identity, parsed))
        return "solution" in parsed

    def valid(task, parsed):
        calls.append(("valid", task.identity, parsed))
        return parsed == "solution: valid"

    def evaluate(task, parsed):
        calls.append(("evaluate", task.identity, parsed))
        return -0.4

    callbacks = EarlyRejectionCallbacks(
        parse=parse,
        unchanged=unchanged,
        has_solution=has_solution,
        valid_solution=valid,
        evaluate=evaluate,
    )
    if callback_overrides:
        callbacks = replace(callbacks, **callback_overrides)
    return task, parent, proposal, callbacks, calls


def test_rejections_are_ordered_and_stop_at_first_failure():
    cases = (
        ("parse", RejectionReason.PARSE_FAILURE, -0.4, ["parse"]),
        ("unchanged", RejectionReason.UNCHANGED, -0.3, ["parse", "unchanged"]),
        ("missing", RejectionReason.MISSING_SOLUTION, -0.2,
         ["parse", "unchanged", "solution"]),
        ("solution: broken", RejectionReason.INVALID_SOLUTION, -0.1,
         ["parse", "unchanged", "solution", "valid"]),
    )
    for code, reason, sentinel, expected_calls in cases:
        task, parent, proposal, callbacks, calls = setup()
        proposal = proposal._replace(code=code)
        decision = decide_proposal(task, parent, proposal, callbacks)
        assert decision.accepted is False
        assert decision.reason is reason
        assert decision.objective == sentinel
        assert [call[0] for call in calls] == expected_calls


def test_valid_negative_objective_is_accepted_and_evaluated_once():
    task, parent, proposal, callbacks, calls = setup()
    decision = decide_proposal(task, parent, proposal, callbacks)
    assert decision.accepted is True
    assert decision.reason is RejectionReason.ACCEPTED
    assert decision.objective == -0.4
    assert [call[0] for call in calls] == ["parse", "unchanged", "solution", "valid", "evaluate"]
    assert all(call[1] == task.identity for call in calls if call[0] != "unchanged")


def test_proposal_must_match_episode_and_parent_before_callbacks():
    task, parent, proposal, callbacks, calls = setup()
    stale = proposal._replace(episode=parent.episode + 1)
    with pytest.raises(ValueError, match="episode parent"):
        decide_proposal(task, parent, stale, callbacks)
    assert calls == []


def test_roadmap_lists_standalone_proposal_decisions():
    roadmap = (Path(__file__).resolve().parents[2] / "docs/roadmap.md").read_text()
    available = roadmap.split("## Available today", 1)[1].split("\n## ", 1)[0]
    entry = next((item for item in available.split("\n- ")
                  if "ttt/reward_shaping.py" in item), "")
    entry = " ".join(entry.split())
    assert "decide_proposal" in entry
    assert "separately from `Gym.verify`" in entry
    assert "ProposalDecision.accepted" in entry
    assert "negative" in entry and "rejection" in entry


