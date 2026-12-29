"""Offline critic handoff tests for adaptive reward shaping."""

import pytest

from libreevolve.plugins.adaptive_reward_shaping import (
    AdaptiveRewardGate,
    Observation,
)


def _evidence(shaped=(1, 2, 3)):
    control = [Observation("a", True, 1, 1), Observation("b", True, 2, 2),
               Observation("c", True, 3, 3)]
    proposed = [Observation(chr(97 + i), True, i + 1, value)
                for i, value in enumerate(shaped)]
    return control, proposed


def _critic(_summary):
    return {"bottleneck": "sparse terminal signal", "term_id": "dense-v1",
            "description": "reward incremental constraint progress"}


def test_diagnosis_is_inert_until_explicit_paired_evidence_promotes():
    gate = AdaptiveRewardGate("maximize")
    result = gate.diagnose("bounded synthetic summary", _critic)
    assert result.accepted
    assert result.diagnosis.bottleneck == "sparse terminal signal"
    assert result.diagnosis.proposal.term_id == "dense-v1"
    assert result.diagnosis.proposal.description == "reward incremental constraint progress"
    assert gate.active_rule is None
    assert gate.decisions == ()

    control, proposed = _evidence()
    decision = gate.promote_diagnosis(result.diagnosis, control, proposed)
    assert decision.accepted and decision.reason == "promoted"
    assert gate.active_rule == "dense-v1"


@pytest.mark.parametrize(("shaped", "reason"), [
    ((3, 2, 1), "ordering_changed"),
    ((1, 2, 3), "validity_regression"),
])
def test_proposal_promotion_rejects_ordering_or_validity_regression(shaped, reason):
    gate = AdaptiveRewardGate("maximize")
    diagnosis = gate.diagnose("summary", _critic).diagnosis
    control, proposed = _evidence(shaped)
    if reason == "validity_regression":
        proposed[0] = Observation("a", False, 1, 1)
    decision = gate.promote_diagnosis(diagnosis, control, proposed)
    assert not decision.accepted and decision.reason == reason
    assert gate.active_rule is None


@pytest.mark.parametrize("payload", [
    None,
    {},
    {"bottleneck": "x", "term_id": "y", "description": "z", "extra": "ignored?"},
    {"bottleneck": "", "term_id": "y", "description": "z"},
    {"bottleneck": "x", "term_id": "", "description": "z"},
    {"bottleneck": "x", "term_id": "y", "description": ""},
])
def test_malformed_critic_results_are_rejected_without_state_change(payload):
    gate = AdaptiveRewardGate("maximize")
    result = gate.diagnose("summary", lambda _summary: payload)
    assert not result.accepted
    assert result.diagnosis is None
    assert gate.active_rule is None
    assert gate.decisions == ()


def test_failing_critic_is_rejected_without_state_change():
    gate = AdaptiveRewardGate("maximize")

    def fail(_summary):
        raise RuntimeError("critic failed")

    result = gate.diagnose("summary", fail)
    assert not result.accepted
    assert result.diagnosis is None
    assert gate.active_rule is None
    assert gate.decisions == ()


@pytest.mark.parametrize("summary", ["", " ", "x" * 4097])
def test_invalid_synthetic_summary_does_not_call_critic(summary):
    gate = AdaptiveRewardGate("maximize")
    called = False

    def critic(_summary):
        nonlocal called
        called = True
        return _critic(_summary)

    result = gate.diagnose(summary, critic)
    assert not result.accepted and result.reason == "invalid_summary"
    assert not called
    assert gate.active_rule is None
    assert gate.decisions == ()


@pytest.mark.parametrize("field", ["bottleneck", "term_id", "description"])
def test_oversized_critic_text_is_rejected_without_changing_active_rule(field):
    gate = AdaptiveRewardGate("maximize")
    assert gate.promote("existing", *_evidence()).accepted
    payload = _critic("")
    payload[field] = "x" * 4097
    result = gate.diagnose("summary", lambda _summary: payload)
    assert not result.accepted and result.reason == "malformed_diagnosis"
    assert gate.active_rule == "existing"
    assert len(gate.decisions) == 1

