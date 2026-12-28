"""Offline tests for the stand-alone stopping-policy module (#356).

Every test drives a ManualClock; nothing sleeps and nothing calls a model.
Goldens use dyadic values (exact in binary floating point) so the pinned
JSON is identical on every platform.
"""

from __future__ import annotations

import json
import math

import pytest

from libreevolve.core import budget_contract
from libreevolve.core.stopping_policy import (
    STOPPING_DECISION_SCHEMA,
    STOPPING_POLICY_STATE_SCHEMA,
    AllOf,
    AnyOf,
    ManualClock,
    ScopeKind,
    ScopeTimeBudget,
    ScoreDirection,
    StopDecision,
    StopReason,
    StoppingController,
    StoppingPolicy,
    StoppingPolicyError,
    TargetScore,
    WallClockDeadline,
    legacy_stop_reason,
    parse_stopping_policy,
)


def _controller(spec, *, start: float = 100.0):
    clock = ManualClock(start)
    controller = StoppingController(parse_stopping_policy(spec), clock=clock)
    controller.start()
    return controller, clock


def _exploding_clock() -> float:
    raise AssertionError("a disabled policy must never read the clock")


# ------------------------------------------------------------------ off


@pytest.mark.parametrize("spec", [None, {}])
def test_policy_off_is_a_no_op(spec):
    assert parse_stopping_policy(spec) is None
    controller = StoppingController(parse_stopping_policy(spec), clock=_exploding_clock)
    controller.start()
    controller.enter_scope("phase", "explore")
    controller.observe_score(1e9)
    controller.exit_scope("phase", "explore")
    assert controller.enabled is False
    assert controller.check() is None
    assert controller.remaining_seconds() is None
    assert controller.record_external_stop(StopReason.STAGNATION_PATIENCE) is None
    assert controller.snapshot() is None
    restored = StoppingController.restore(None, None, clock=_exploding_clock)
    assert restored.enabled is False and restored.check() is None


def test_typed_reasons_do_not_touch_frozen_stop_reasons():
    typed = {reason.value for reason in StopReason}
    assert typed.isdisjoint(budget_contract.STOP_REASONS)
    for reason in StopReason:
        assert legacy_stop_reason(reason) in budget_contract.STOP_REASONS
    assert legacy_stop_reason(StopReason.WALL_CLOCK_DEADLINE) == "max_runtime_seconds"


# --------------------------------------------------------------- target


def test_immediate_stop_when_seed_already_meets_target():
    controller, _clock = _controller({"target": {"threshold": 0.75}})
    assert controller.check() is None
    controller.observe_score(0.75)
    decision = controller.check()
    assert decision is not None
    assert decision.reason is StopReason.TARGET_REACHED
    assert decision.elapsed_seconds == 0.0
    assert decision.best_score == 0.75
    assert decision.legacy_stop_reason == "completed"


def test_target_uses_declared_tolerance_not_exact_equality():
    # A last-bit miss below the threshold is accepted by the default tolerance.
    controller, _ = _controller({"target": {"threshold": 0.3}})
    controller.observe_score(0.3 - 1e-12)
    assert controller.check() is not None

    strict, _ = _controller({"target": {"threshold": 0.3, "absolute_tolerance": 0.0}})
    strict.observe_score(0.3 - 1e-12)
    assert strict.check() is None

    relative, _ = _controller(
        {"target": {"threshold": 1000.0, "absolute_tolerance": 0.0, "relative_tolerance": 1e-3}}
    )
    relative.observe_score(999.5)
    decision = relative.check()
    assert decision is not None and math.isclose(decision.tolerance, 1.0)


def test_minimize_target_and_invalid_scores_are_ignored():
    controller, _ = _controller({"target": {"threshold": 2.0, "direction": "minimize"}})
    controller.observe_score(1.0, valid=False)
    controller.observe_score(float("nan"))
    controller.observe_score(float("-inf"))
    controller.observe_score(None)
    controller.observe_score(5.0)
    assert controller.check() is None
    assert controller.best_score("minimize") == 5.0
    controller.observe_score(1.5)
    decision = controller.check()
    assert decision.reason is StopReason.TARGET_REACHED
    assert decision.direction is ScoreDirection.MINIMIZE


# ------------------------------------------------------------- deadline


def test_wall_clock_deadline_fires_mid_run():
    controller, clock = _controller({"wall_clock_seconds": 60.0})
    fired_at = None
    for generation in range(100):
        if controller.check() is not None:
            fired_at = generation
            break
        clock.advance(7.5)
    assert fired_at == 8  # 8 * 7.5 == 60.0
    decision = controller.decision
    assert decision.reason is StopReason.WALL_CLOCK_DEADLINE
    assert decision.deadline_seconds == 60.0
    assert controller.remaining_seconds() == 0.0


def test_decision_latches_and_clock_never_runs_backwards():
    controller, clock = _controller({"wall_clock_seconds": 10.0})
    clock.advance(4.0)
    assert controller.elapsed_seconds() == 4.0
    clock._now -= 3.0  # simulate a backwards step
    assert controller.elapsed_seconds() == 4.0
    clock.advance(10.0)
    first = controller.check()
    clock.advance(100.0)
    assert controller.check() is first


# ---------------------------------------------------------------- scope


def test_scope_time_budget_counts_only_time_inside_the_scope():
    controller, clock = _controller(
        {"scope_budgets": [{"scope_kind": "island", "scope": "2", "seconds": 10.0}]}
    )
    clock.advance(50.0)
    controller.enter_scope(ScopeKind.ISLAND, "2")
    clock.advance(6.0)
    controller.exit_scope(ScopeKind.ISLAND, "2")
    clock.advance(50.0)
    assert controller.check() is None
    controller.enter_scope("island", "2")
    clock.advance(4.0)
    decision = controller.check()
    assert decision.reason is StopReason.SCOPE_TIME_BUDGET
    assert decision.scope_kind is ScopeKind.ISLAND and decision.scope == "2"
    assert decision.scope_elapsed_seconds == 10.0


def test_scope_misuse_fails_closed():
    controller, _ = _controller({"wall_clock_seconds": 1.0})
    with pytest.raises(StoppingPolicyError):
        controller.exit_scope("phase", "x")
    controller.enter_scope("phase", "x")
    with pytest.raises(StoppingPolicyError):
        controller.enter_scope("phase", "x")


# ------------------------------------------------------------- combined


def test_any_rule_first_satisfied_child_wins():
    controller, clock = _controller(
        {"wall_clock_seconds": 30.0, "target": {"threshold": 1.0}, "combine": "any"}
    )
    clock.advance(10.0)
    controller.observe_score(1.0)
    decision = controller.check()
    assert decision.reason is StopReason.TARGET_REACHED
    assert decision.rule_path == "rule.any[1]"


def test_all_rule_requires_every_child():
    controller, clock = _controller(
        {"wall_clock_seconds": 30.0, "target": {"threshold": 1.0}, "combine": "all"}
    )
    controller.observe_score(2.0)
    assert controller.check() is None  # target met, deadline not
    clock.advance(30.0)
    decision = controller.check()
    assert decision.reason is StopReason.WALL_CLOCK_DEADLINE
    assert decision.contributing_reasons == (
        StopReason.WALL_CLOCK_DEADLINE,
        StopReason.TARGET_REACHED,
    )
    assert decision.rule_path == "rule"


def test_nested_rule_tree_and_root_deadline():
    policy = parse_stopping_policy(
        {
            "kind": "any",
            "rules": [
                {"kind": "wall_clock_deadline", "seconds": 120.0},
                {
                    "kind": "all",
                    "rules": [
                        {"kind": "wall_clock_deadline", "seconds": 20.0},
                        {"kind": "target_score", "threshold": 0.5},
                    ],
                },
            ],
        }
    )
    assert isinstance(policy.rule, AnyOf) and isinstance(policy.rule.rules[1], AllOf)
    # The 20 s deadline sits under ``all`` and cannot stop the run alone.
    assert policy.deadline_seconds() == 120.0
    clock = ManualClock()
    controller = StoppingController(policy, clock=clock)
    controller.start()
    clock.advance(25.0)
    assert controller.check() is None
    controller.observe_score(0.5)
    assert controller.check().rule_path == "rule.any[1]"


# --------------------------------------------------------------- resume


def test_resume_continues_elapsed_budget_instead_of_restarting():
    spec = {
        "wall_clock_seconds": 60.0,
        "scope_budgets": [{"scope_kind": "phase", "scope": "explore", "seconds": 40.0}],
    }
    controller, clock = _controller(spec)
    controller.enter_scope("phase", "explore")
    clock.advance(25.0)
    controller.observe_score(0.25)
    snapshot = json.loads(json.dumps(controller.snapshot()))
    assert snapshot["schema"] == STOPPING_POLICY_STATE_SCHEMA
    assert math.isclose(snapshot["elapsed_seconds"], 25.0)
    assert math.isclose(snapshot["scope_elapsed_seconds"]["phase:explore"], 25.0)

    # A new process: unrelated monotonic origin, budget carried over.
    new_clock = ManualClock(9_000.0)
    resumed = StoppingController.restore(snapshot, parse_stopping_policy(spec), clock=new_clock)
    resumed.start()
    assert math.isclose(resumed.elapsed_seconds(), 25.0)
    assert math.isclose(resumed.remaining_seconds(), 35.0)
    assert resumed.best_score("maximize") == 0.25
    resumed.enter_scope("phase", "explore")
    new_clock.advance(15.0)
    decision = resumed.check()
    assert decision.reason is StopReason.SCOPE_TIME_BUDGET
    assert math.isclose(decision.scope_elapsed_seconds, 40.0)
    assert math.isclose(decision.elapsed_seconds, 40.0)


def test_resume_round_trips_a_latched_decision():
    controller, clock = _controller({"wall_clock_seconds": 5.0})
    clock.advance(5.0)
    decision = controller.check()
    snapshot = controller.snapshot()
    resumed = StoppingController.restore(snapshot, parse_stopping_policy({"wall_clock_seconds": 5.0}), clock=ManualClock())
    assert resumed.check() == decision


def test_resume_fails_closed_on_mismatch_or_tamper():
    controller, _ = _controller({"wall_clock_seconds": 5.0})
    snapshot = controller.snapshot()
    with pytest.raises(StoppingPolicyError, match="differs"):
        StoppingController.restore(snapshot, parse_stopping_policy({"wall_clock_seconds": 6.0}))
    with pytest.raises(StoppingPolicyError, match="disables"):
        StoppingController.restore(snapshot, None)
    with pytest.raises(StoppingPolicyError, match="without its saved state"):
        StoppingController.restore(None, parse_stopping_policy({"wall_clock_seconds": 5.0}))
    tampered = dict(snapshot, policy_sha256="0" * 64)
    with pytest.raises(StoppingPolicyError, match="tampered"):
        StoppingController.restore(tampered, parse_stopping_policy({"wall_clock_seconds": 5.0}))
    negative = dict(snapshot, elapsed_seconds=-1.0)
    with pytest.raises(StoppingPolicyError):
        StoppingController.restore(negative, parse_stopping_policy({"wall_clock_seconds": 5.0}))


def test_external_stagnation_stop_is_recorded_with_shared_label():
    controller, clock = _controller({"wall_clock_seconds": 600.0})
    clock.advance(3.0)
    decision = controller.record_external_stop(StopReason.STAGNATION_PATIENCE, detail="no improvement")
    assert decision.reason.value == "stagnation_patience"
    assert decision.rule_path == "external"
    assert controller.check() is decision


# --------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    "spec",
    [
        {"wall_clock_seconds": 0},
        {"wall_clock_seconds": float("inf")},
        {"wall_clock_seconds": True},
        {"target": {"threshold": float("nan")}},
        {"target": {"threshold": 1.0, "direction": "up"}},
        {"target": {"threshold": 1.0, "absolute_tolerance": -1.0}},
        {"scope_budgets": [{"scope_kind": "worker", "scope": "a", "seconds": 1}]},
        {"scope_budgets": [{"scope_kind": "phase", "scope": "", "seconds": 1}]},
        {"combine": "any"},
        {"wall_clock_seconds": 1.0, "combine": "xor"},
        {"wall_clock_seconds": 1.0, "surprise": 1},
        {"kind": "any", "rules": []},
        {"kind": "mystery"},
        {"schema": "libreevolve.stopping_policy.v0", "rule": {"kind": "wall_clock_deadline", "seconds": 1}},
        [1, 2],
    ],
)
def test_malformed_policies_are_rejected(spec):
    with pytest.raises(StoppingPolicyError):
        parse_stopping_policy(spec)


def test_policy_record_round_trips():
    policy = parse_stopping_policy(
        {
            "wall_clock_seconds": 3600.0,
            "target": {"threshold": 0.5, "direction": "minimize"},
            "scope_budgets": [{"scope_kind": "island", "scope": "0", "seconds": 600.0}],
        }
    )
    assert parse_stopping_policy(policy.to_record()) == policy
    assert len(policy.target_rules()) == 1 and len(policy.scope_rules()) == 1
    direct = StoppingPolicy(
        AnyOf(
            (
                WallClockDeadline(3600.0),
                TargetScore(0.5, ScoreDirection.MINIMIZE),
                ScopeTimeBudget(ScopeKind.ISLAND, "0", 600.0),
            )
        )
    )
    assert direct.fingerprint == policy.fingerprint


def test_decision_record_rejects_mismatched_legacy_label():
    record = StopDecision(StopReason.TARGET_REACHED, "rule", 1.0).to_record()
    assert StopDecision.from_record(record).reason is StopReason.TARGET_REACHED
    with pytest.raises(StoppingPolicyError):
        StopDecision.from_record(dict(record, legacy_stop_reason="max_runtime_seconds"))
    with pytest.raises(StoppingPolicyError):
        StopDecision.from_record(dict(record, extra=1))


# --------------------------------------------------------------- goldens

GOLDEN_POLICY_SHA256 = "70a91a5422dda4ec7f44ca58a2876431a44dddd381aa5478d8312d3812187019"  # pragma: allowlist secret

GOLDEN_DECISION = {
    "schema": STOPPING_DECISION_SCHEMA,
    "reason": "target_reached",
    "legacy_stop_reason": "completed",
    "rule_path": "rule.any[1]",
    "elapsed_seconds": 12.5,
    "contributing_reasons": ["target_reached"],
    "threshold": 0.5,
    "direction": "maximize",
    "tolerance": 0.25,
    "best_score": 0.375,
}


def _golden_run():
    spec = {
        "wall_clock_seconds": 60.0,
        "target": {"threshold": 0.5, "absolute_tolerance": 0.25},
    }
    controller, clock = _controller(spec)
    clock.advance(12.5)
    controller.observe_score(0.125)
    controller.observe_score(0.375)
    return controller


def test_golden_decision_record_is_pinned():
    controller = _golden_run()
    decision = controller.check()
    assert json.dumps(decision.to_record(), sort_keys=True) == json.dumps(GOLDEN_DECISION, sort_keys=True)


def test_golden_state_record_is_pinned():
    controller = _golden_run()
    controller.check()
    snapshot = controller.snapshot()
    assert sorted(snapshot) == [
        "best_maximize",
        "best_minimize",
        "decision",
        "elapsed_seconds",
        "policy",
        "policy_sha256",
        "schema",
        "scope_elapsed_seconds",
    ]
    assert snapshot["policy_sha256"] == GOLDEN_POLICY_SHA256
    assert snapshot["policy"] == {
        "schema": "libreevolve.stopping_policy.v1",
        "rule": {
            "kind": "any",
            "rules": [
                {"kind": "wall_clock_deadline", "seconds": 60.0},
                {
                    "kind": "target_score",
                    "threshold": 0.5,
                    "direction": "maximize",
                    "absolute_tolerance": 0.25,
                    "relative_tolerance": 0.0,
                },
            ],
        },
    }
    assert snapshot["decision"] == GOLDEN_DECISION
    assert snapshot["best_minimize"] == 0.125 and snapshot["best_maximize"] == 0.375


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rule_path", None),
        ("rule_path", 123),
        ("rule_path", []),
        ("contributing_reasons", "wall_clock_deadline"),
        ("contributing_reasons", {"wall_clock_deadline": 1}),
        ("contributing_reasons", []),
        ("contributing_reasons", ["target_reached"]),
        ("contributing_reasons", ["wall_clock_deadline", "unknown"]),
        ("elapsed_seconds", 11.0),
    ],
)
def test_restore_rejects_mutated_latched_decision(field, value):
    controller, clock = _controller({"wall_clock_seconds": 5.0})
    clock.advance(5.0)
    controller.check()
    clock.advance(5.0)
    snapshot = controller.snapshot()
    snapshot["decision"][field] = value
    with pytest.raises(StoppingPolicyError):
        StoppingController.restore(snapshot, controller.policy, clock=ManualClock())


@pytest.mark.parametrize("field", ["scope_elapsed_seconds", "tolerance"])
def test_decision_rejects_negative_durations_and_tolerances(field):
    spec = {"kind": "scope_time_budget", "scope_kind": "phase", "scope": "x", "seconds": 2}
    if field == "tolerance":
        spec = {"kind": "target_score", "threshold": 1}
    controller, clock = _controller(spec)
    controller.enter_scope("phase", "x")
    controller.observe_score(1)
    clock.advance(2)
    assert controller.check() is not None
    snapshot = controller.snapshot()
    snapshot["decision"][field] = -1
    with pytest.raises(StoppingPolicyError):
        StoppingController.restore(snapshot, controller.policy, clock=ManualClock())


def test_latched_decision_saved_later_and_resumed_scope_round_trip():
    spec = {"kind": "scope_time_budget", "scope_kind": "phase", "scope": "x", "seconds": 2}
    controller, clock = _controller(spec)
    controller.enter_scope("phase", "x")
    clock.advance(1)
    resumed_clock = ManualClock(1000)
    resumed = StoppingController.restore(controller.snapshot(), controller.policy, clock=resumed_clock)
    resumed.start()
    resumed.enter_scope("phase", "x")
    resumed_clock.advance(1)
    decision = resumed.check()
    resumed_clock.advance(3)
    snapshot = resumed.snapshot()
    assert snapshot["elapsed_seconds"] == 5
    assert decision.elapsed_seconds == 2
    assert StoppingController.restore(snapshot, resumed.policy, clock=ManualClock()).check() == decision


def test_nested_and_external_decisions_round_trip():
    spec = {"kind": "all", "rules": [
        {"kind": "any", "rules": [
            {"kind": "wall_clock_deadline", "seconds": 1},
            {"kind": "target_score", "threshold": 1},
        ]},
        {"kind": "all", "rules": [
            {"kind": "target_score", "threshold": 1},
            {"kind": "wall_clock_deadline", "seconds": 1},
        ]},
    ]}
    controller, clock = _controller(spec)
    controller.observe_score(1)
    clock.advance(1)
    decision = controller.check()
    assert len(decision.contributing_reasons) == 3
    assert StoppingController.restore(controller.snapshot(), controller.policy, clock=ManualClock()).check() == decision
    external, _ = _controller(spec)
    decision = external.record_external_stop(StopReason.STAGNATION_PATIENCE)
    assert StoppingController.restore(external.snapshot(), external.policy, clock=ManualClock()).check() == decision
