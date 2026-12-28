"""Offline evidence gates for proposed auxiliary rewards."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from libreevolve.plugins.adaptive_reward_shaping import (
    AdaptiveRewardGate,
    Observation,
)


def obs(candidate, primary, shaped, valid=True):
    return Observation(candidate, valid, primary, shaped)


def evidence():
    return (
        [obs("a", 1, 1), obs("b", 2, 2), obs("c", 3, 3)],
        [obs("c", 3, 5), obs("a", 1, 2), obs("b", 2, 4)],
    )


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_safe_promotion_and_strict_ordering(direction):
    gate = AdaptiveRewardGate(direction)
    control, proposed = evidence()
    decision = gate.promote("rule-1", control, proposed)
    assert decision.accepted and decision.reason == "promoted"
    assert (decision.total, decision.control_valid, decision.proposed_valid) == (3, 3, 3)
    assert gate.active_rule == "rule-1"
    inverted = [replace(o, shaped=-o.shaped) for o in proposed]
    result = gate.promote("rule-2", control, inverted)
    assert not result.accepted and result.reason == "ordering_changed"
    assert gate.active_rule == "rule-1"


def test_ties_do_not_require_shaped_ties_but_strict_pairs_stay_strict():
    gate = AdaptiveRewardGate("maximize")
    control = [obs("a", 1, 1), obs("b", 1, 1), obs("c", 2, 2)]
    proposed = [obs("a", 1, 0), obs("b", 1, 1), obs("c", 2, 2)]
    assert gate.promote("one", control, proposed).accepted
    proposed[-1] = obs("c", 2, 1)
    assert gate.promote("two", control, proposed).reason == "ordering_changed"
    tied = [obs("a", 1, 0), obs("b", 1, 1)]
    assert gate.promote("two", tied, tied).reason == "insufficient_ordering_evidence"


@pytest.mark.parametrize("change", ["missing", "duplicate", "nan", "mismatch", "eligibility", "empty"])
def test_bad_evidence_is_rejected_without_changing_rule(change):
    gate = AdaptiveRewardGate("maximize")
    control, proposed = evidence()
    assert gate.promote("one", control, proposed).accepted
    if change == "missing":
        proposed.pop()
    elif change == "duplicate":
        proposed[0] = proposed[1]
    elif change == "nan":
        proposed[0] = replace(proposed[0], shaped=float("nan"))
    elif change == "mismatch":
        proposed[0] = replace(proposed[0], primary=99)
    elif change == "eligibility":
        control[0] = replace(control[0], valid=False)
    else:
        control, proposed = [], []
    assert not gate.promote("two", control, proposed).accepted
    assert gate.active_rule == "one"


def test_regression_rolls_back_and_restores_previous_rule():
    gate = AdaptiveRewardGate("maximize")
    control, proposed = evidence()
    assert gate.promote("one", control, proposed).accepted
    assert gate.promote("two", control, proposed).accepted
    proposed[0] = replace(proposed[0], valid=False)
    decision = gate.validate(control, proposed, rule="two")
    assert decision.reason == "validity_regression" and not decision.accepted
    assert gate.active_rule == "one"
    assert gate.validate(control, proposed, rule="one").reason == "validity_regression"
    assert gate.active_rule is None


def test_validation_rolls_back_net_loss_even_with_eligibility_gain():
    gate = AdaptiveRewardGate("maximize")
    assert gate.promote("one", *evidence()).accepted
    assert gate.promote("two", *evidence()).accepted
    control = [obs("a", 1, 1), obs("b", 2, 2), obs("c", 3, 3),
               obs("d", 4, 4, valid=False)]
    proposed = [obs("a", 1, 1), obs("b", 2, 2, valid=False),
                obs("c", 3, 3, valid=False), obs("d", 4, 4)]
    decision = gate.validate(control, proposed, rule="two")
    assert not decision.accepted and decision.reason == "validity_regression"
    assert (decision.total, decision.control_valid, decision.proposed_valid) == (4, 3, 2)
    assert gate.decisions[-1] == decision
    assert gate.active_rule == "one"


@pytest.mark.parametrize("keep_c_valid", [False, True])
@pytest.mark.parametrize("reward_b", [1, 2], ids=["inversion", "collapse"])
def test_eligibility_gain_does_not_mask_ordering_regression(keep_c_valid, reward_b):
    gate = AdaptiveRewardGate("maximize")
    assert gate.promote("one", *evidence()).accepted
    assert gate.promote("two", *evidence()).accepted
    control = [obs("a", 1, 1), obs("b", 2, 2), obs("c", 3, 3),
               obs("d", 4, 4, valid=False)]
    proposed = [obs("a", 1, 2), obs("b", 2, reward_b),
                obs("c", 3, 3, valid=keep_c_valid), obs("d", 4, 4)]
    decision = gate.validate(control, proposed, rule="two")
    assert not decision.accepted and decision.reason == "ordering_changed"
    assert (decision.total, decision.control_valid, decision.proposed_valid) == (
        4, 3, 4 if keep_c_valid else 3
    )
    assert gate.decisions[-1] == decision
    assert gate.active_rule == "one"


def test_eligibility_gain_and_inconsistent_evidence_do_not_trigger_rollback():
    gate = AdaptiveRewardGate("maximize")
    assert gate.promote("one", *evidence()).accepted
    control = [obs("a", 1, 1), obs("b", 2, 2), obs("c", 3, 3),
               obs("d", 4, 4, valid=False)]
    proposed = [obs("a", 1, 1), obs("b", 2, 2, valid=False),
                obs("c", 3, 3), obs("d", 4, 4)]
    assert gate.validate(control, proposed, rule="one").reason == "invalid_gained_eligibility"
    proposed[2] = replace(proposed[2], valid=False)
    mismatched = [replace(proposed[0], primary=99), *proposed[1:]]
    assert gate.validate(control, mismatched, rule="one").reason == "primary_mismatch"
    assert gate.validate(control, proposed[:-1], rule="one").reason == "unaligned_evidence"
    assert gate.active_rule == "one"


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
@pytest.mark.parametrize("higher_reward", [1, 2])
def test_validation_rolls_back_lost_strict_order(direction, higher_reward):
    gate = AdaptiveRewardGate(direction)
    assert gate.promote("one", *evidence()).accepted
    assert gate.promote("two", *evidence()).accepted
    control = [obs("a", 1, 1), obs("b", 1, 1), obs("c", 2, 2)]
    proposed = [obs("c", 2, 3), obs("a", 1, 2), obs("b", 1, 0)]
    assert gate.validate(control, proposed, rule="two").accepted

    proposed[0] = replace(proposed[0], shaped=higher_reward)
    decision = gate.validate(control, proposed, rule="two")
    assert not decision.accepted and decision.reason == "ordering_changed"
    assert (decision.total, decision.control_valid, decision.proposed_valid) == (3, 3, 3)
    assert gate.decisions[-1] == decision
    assert gate.active_rule == "one"


def test_invalid_monitoring_does_not_trigger_rollback():
    gate = AdaptiveRewardGate("maximize")
    control, proposed = evidence()
    gate.promote("one", control, proposed)
    assert gate.validate(control, proposed[:-1], rule="one").reason == "unaligned_evidence"
    assert gate.active_rule == "one"
    assert gate.validate(control, proposed, rule="one").reason == "validated"


def test_decisions_are_bounded_and_immutable():
    gate = AdaptiveRewardGate("maximize", history_limit=2)
    control, proposed = evidence()
    for n in range(4):
        gate.promote(str(n), control, proposed)
    assert len(gate.decisions) == 2
    with pytest.raises((AttributeError, TypeError)):
        gate.decisions[0].reason = "changed"


def test_concurrent_promotions_leave_complete_history():
    gate = AdaptiveRewardGate("maximize", history_limit=40)
    control, proposed = evidence()
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda n: gate.promote(str(n), control, proposed), range(40)))
    assert all(d.accepted for d in results)
    assert len(gate.decisions) == 40
    assert gate.active_rule in {str(n) for n in range(40)}


def test_stale_validation_and_duplicate_promotion_leave_rollback_intact():
    gate = AdaptiveRewardGate("maximize")
    control, proposed = evidence()
    gate.promote("one", control, proposed)
    gate.promote("two", control, proposed)
    assert gate.promote("two", control, proposed).reason == "already_active"
    proposed[0] = replace(proposed[0], valid=False)
    assert gate.validate(control, proposed, rule="one").reason == "stale_rule"
    assert gate.active_rule == "two"
    assert gate.validate(control, proposed, rule="two").reason == "validity_regression"
    assert gate.active_rule == "one"


def test_monitoring_requires_valid_control_and_rule_identity():
    gate = AdaptiveRewardGate("maximize")
    control, proposed = evidence()
    gate.promote("one", control, proposed)
    invalid = [replace(item, valid=False) for item in control]
    assert gate.validate(invalid, invalid, rule="one").reason == "insufficient_valid_control"
    assert gate.active_rule == "one"
