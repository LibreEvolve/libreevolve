"""Offline tests for per-role-route quarantine with capped exponential cooldown (#361).

Scripted fake backends decide when they fail, so every transition is
deterministic. The cooldown clock is the quarantine key's logical-call counter,
so no sleeps or wall-clock time are involved.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.llm.diagnostics_policy import validate_llm_provider_diagnostics_summary
from libreevolve.llm.ensemble import LLMBackendsQuarantinedError, LLMEnsemble
from libreevolve.llm.live_cancellation import ProviderCallCancelled, ProviderFailureReason
from libreevolve.llm.quarantine_cooldown import (
    QUARANTINE_COOLDOWN_STATE_SCHEMA,
    QUARANTINE_TRANSITION_SCHEMA,
    CooldownSpec,
    QuarantineCooldown,
    QuarantineCooldownError,
    parse_quarantine_cooldowns,
)

sys.path.insert(0, str(Path(__file__).parent))
import ensemble_golden  # noqa: E402


class ScriptedBackend:
    """Fails while ``failing`` is true; logs every role it serves."""

    def __init__(self, name: str, *, failing: bool = False) -> None:
        self.model = name
        self.name = name
        self.failing = failing
        self.calls: list[str] = []

    def generate(self, prompt: str, role: str | None = None) -> str:
        self.calls.append(str(role))
        if self.failing:
            raise RuntimeError(f"{self.name} scripted failure")
        return f"{self.name}:{role}:{len(prompt)}"


class CancellingBackend(ScriptedBackend):
    def generate(self, prompt: str, role: str | None = None) -> str:
        self.calls.append(str(role))
        raise ProviderCallCancelled("controller cancelled", reason=ProviderFailureReason.CANCELLED_CONTROLLER)


COOLDOWN = {"mutation": {"base_calls": 2, "max_calls": 5}}


def _single_route_ensemble(**overrides) -> tuple[LLMEnsemble, ScriptedBackend]:
    flaky = ScriptedBackend("flaky", failing=True)
    kwargs = dict(
        selection_seed=3,
        max_retries=0,
        role_failure_quarantine_after={"mutation": 1},
        role_routes={"mutation": {"backends": [0]}},
        role_quarantine_cooldown=COOLDOWN,
    )
    kwargs.update(overrides)
    ensemble = LLMEnsemble([flaky, ScriptedBackend("spare")], **kwargs)
    return ensemble, flaky


def _call(ensemble: LLMEnsemble, role: str = "mutation") -> str:
    """Return 'ok', 'error' or 'quarantined' for one logical call."""
    try:
        ensemble.generate("prompt", role=role)
    except LLMBackendsQuarantinedError:
        return "quarantined"
    except RuntimeError:
        return "error"
    return "ok"


def _transitions(ensemble: LLMEnsemble) -> list[tuple[str, int, int | None]]:
    return [
        (item["event"], item["level"], item["cooldown_calls"])
        for record in ensemble.call_history
        for item in record.get("quarantine_transitions", [])
    ]


# ---------------------------------------------------------------------------
# Cooldown schedule


def test_cooldown_doubles_until_cap_and_success_recovers():
    ensemble, flaky = _single_route_ensemble()
    # call 1 fails -> entered (2 calls); calls 2 quarantined; call 3 released and
    # fails -> reentered (4); calls 4-6 quarantined; call 7 fails -> reentered (cap 5)
    outcomes = [_call(ensemble) for _ in range(7)]
    assert outcomes == ["error", "quarantined", "error", "quarantined", "quarantined", "quarantined", "error"]
    assert _transitions(ensemble) == [
        ("entered", 0, 2),
        ("released", 0, None),
        ("reentered", 1, 4),
        ("released", 1, None),
        ("reentered", 2, 5),
    ]
    flaky.failing = False
    outcomes = [_call(ensemble) for _ in range(5)]
    assert outcomes == ["quarantined"] * 4 + ["ok"]
    assert _transitions(ensemble)[-2:] == [("released", 2, None), ("recovered", 0, None)]
    assert flaky.calls == ["mutation"] * 4  # quarantined calls never reached it


def test_transition_records_are_versioned_and_complete():
    ensemble, _ = _single_route_ensemble()
    _call(ensemble)
    transition = ensemble.last_call["quarantine_transitions"][0]
    assert transition == {
        "schema": QUARANTINE_TRANSITION_SCHEMA,
        "policy": "role_route_capped_exponential_call_cooldown_v1",
        "event": "entered",
        "quarantine_key": "mutation",
        "backend_idx": 0,
        "level": 0,
        "cooldown_calls": 2,
        "release_at_call": 3,
        "role_call_clock": 1,
    }
    assert ensemble.last_call["provider_failure_policy"]["backend_quarantined"] is True


def test_probation_failure_records_its_own_decision():
    ensemble, _ = _single_route_ensemble()
    for _ in range(3):
        _call(ensemble)
    policy = ensemble.last_call["provider_failure_policy"]
    assert policy["quarantine_decision"] == "quarantined_role_backend_on_probation_failure"


def test_route_role_quarantine_is_shared_by_route_labels():
    flaky = ScriptedBackend("flaky", failing=True)
    ensemble = LLMEnsemble(
        [ScriptedBackend("m"), flaky],
        selection_seed=1,
        max_retries=0,
        role_failure_quarantine_after={"feedback": 1},
        role_routes={"mutation": {"backends": [0]}, "feedback": {"backends": [1]}},
        role_quarantine_cooldown={"feedback": {"base_calls": 3, "max_calls": 3}},
    )
    assert _call(ensemble, "feedback:style") == "error"
    # A different feedback label shares the route's quarantine and clock.
    assert _call(ensemble, "feedback:correctness") == "quarantined"
    assert _call(ensemble, "mutation") == "ok"  # other routes are unaffected
    transition = ensemble.call_history[0]["quarantine_transitions"][0]
    assert transition["quarantine_key"] == "feedback"


def test_fallback_skips_quarantined_backend_within_route():
    flaky, healthy = ScriptedBackend("flaky", failing=True), ScriptedBackend("healthy")
    ensemble = LLMEnsemble(
        [flaky, healthy],
        selection_seed=0,
        max_retries=0,
        role_failure_quarantine_after={"mutation": 1},
        role_routes={"mutation": {"backends": [0, 1], "weights": [1.0, 1.0]}},
        role_quarantine_cooldown={"mutation": {"base_calls": 50, "max_calls": 50}},
    )
    for _ in range(12):
        assert _call(ensemble) == "ok"
    assert len(flaky.calls) == 1  # quarantined after its single failure


def test_without_cooldown_threshold_quarantine_is_unchanged():
    ensemble, _ = _single_route_ensemble(role_quarantine_cooldown=None)
    outcomes = [_call(ensemble) for _ in range(4)]
    assert outcomes == ["error"] + ["quarantined"] * 3
    assert _transitions(ensemble) == []
    assert "provider_quarantine_cooldown_state" not in ensemble.scheduler_state
    assert "provider_quarantine_cooldown" not in ensemble.provider_diagnostics_summary


# ---------------------------------------------------------------------------
# Cancellation is neither failure nor success


def test_cancellation_is_not_counted_and_not_retried():
    cancelling = CancellingBackend("cancelling")
    ensemble = LLMEnsemble(
        [cancelling, ScriptedBackend("spare")],
        selection_seed=0,
        max_retries=3,
        role_failure_quarantine_after={"mutation": 1},
        role_routes={"mutation": {"backends": [0, 1], "weights": [1.0, 1e-9]}},
        role_quarantine_cooldown=COOLDOWN,
    )
    counts_before = ensemble.counts
    with pytest.raises(ProviderCallCancelled):
        ensemble.generate("prompt", role="mutation")
    record = ensemble.last_call
    assert len(cancelling.calls) == 1  # no retry and no fallback after a cancel
    assert record["will_retry"] is False and record["will_fallback"] is False
    assert record["provider_failure_policy"]["quarantine_decision"] == "not_counted_cancellation"
    assert record["provider_failure_policy"]["penalty_decision"] == "not_penalized_cancellation"
    assert ensemble.counts == counts_before
    state = ensemble.scheduler_state
    assert state["provider_failure_policy_state"]["roles"] == {}
    assert state["provider_quarantine_cooldown_state"]["transition_counts"]["entered"] == 0


def test_deadline_cancellation_still_counts_as_failure():
    class DeadlineBackend(ScriptedBackend):
        def generate(self, prompt, role=None):
            raise ProviderCallCancelled("attempt deadline", reason=ProviderFailureReason.CANCELLED_DEADLINE)

    ensemble = LLMEnsemble(
        [DeadlineBackend("slow")],
        max_retries=0,
        role_failure_quarantine_after={"mutation": 1},
    )
    with pytest.raises(ProviderCallCancelled):
        ensemble.generate("prompt")
    assert ensemble.last_call["provider_failure_policy"]["backend_quarantined"] is True


# ---------------------------------------------------------------------------
# Snapshot, restore and diagnostics


def test_snapshot_restore_resumes_mid_cooldown_identically():
    original, _ = _single_route_ensemble()
    for _ in range(4):
        _call(original)
    saved = json.loads(json.dumps(original.scheduler_state))
    resumed, resumed_flaky = _single_route_ensemble()
    resumed.restore_scheduler_state(saved)
    def selection_state(ensemble: LLMEnsemble) -> dict:
        state = ensemble.scheduler_state
        state.pop("call_history_retention")  # call history is not part of a restore
        return state

    assert selection_state(resumed) == selection_state(original)
    assert resumed.reward_state_fingerprint == original.reward_state_fingerprint
    tail_original = [_call(original) for _ in range(4)]
    tail_resumed = [_call(resumed) for _ in range(4)]
    assert tail_resumed == tail_original == ["quarantined", "quarantined", "error", "quarantined"]
    assert resumed.scheduler_state["provider_quarantine_cooldown_state"] == (
        original.scheduler_state["provider_quarantine_cooldown_state"]
    )
    assert len(resumed_flaky.calls) == 1


def test_restore_rejects_cooldown_state_without_cooldown_config():
    original, _ = _single_route_ensemble()
    _call(original)
    plain, _ = _single_route_ensemble(role_quarantine_cooldown=None)
    with pytest.raises(ValueError, match="without role_quarantine_cooldown"):
        plain.restore_scheduler_state(original.scheduler_state)


def test_restore_rejects_different_cooldown_config():
    original, _ = _single_route_ensemble()
    _call(original)
    other, _ = _single_route_ensemble(
        role_quarantine_cooldown={"mutation": {"base_calls": 3, "max_calls": 5}}
    )
    with pytest.raises(QuarantineCooldownError, match="different cooldown configuration"):
        other.restore_scheduler_state(original.scheduler_state)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(extra=1),
        lambda s: s.update(schema="libreevolve.provider_quarantine_cooldown_state.v0"),
        lambda s: s["clocks"].update(mutation=-1),
        lambda s: s["backends"]["mutation"][0].update(backend_idx=9),
        lambda s: s["backends"]["mutation"][0].update(probation=True),
        lambda s: s["backends"]["mutation"][0].update(release_at_call=None),
        lambda s: s["transition_counts"].pop("entered"),
    ],
)
def test_restore_rejects_corrupt_cooldown_state(mutate):
    original, _ = _single_route_ensemble()
    _call(original)
    state = json.loads(json.dumps(original.scheduler_state))
    mutate(state["provider_quarantine_cooldown_state"])
    fresh, _ = _single_route_ensemble()
    with pytest.raises(ValueError):
        fresh.restore_scheduler_state(state)


def test_restore_of_pre_cooldown_snapshot_restarts_clocks():
    plain, _ = _single_route_ensemble(role_quarantine_cooldown=None)
    _call(plain)
    resumed, _ = _single_route_ensemble()
    resumed.restore_scheduler_state(plain.scheduler_state)
    snapshot = resumed.scheduler_state["provider_quarantine_cooldown_state"]
    assert snapshot["clocks"] == {"mutation": 0}


def test_diagnostics_summary_reports_cooldown_and_validates():
    ensemble, _ = _single_route_ensemble()
    for _ in range(3):
        _call(ensemble)
    summary = ensemble.provider_diagnostics_summary
    cooldown = summary["provider_quarantine_cooldown"]
    assert cooldown["schema"] == QUARANTINE_COOLDOWN_STATE_SCHEMA
    assert cooldown["transition_counts"] == {"entered": 1, "released": 1, "reentered": 1, "recovered": 0}
    assert [item["event"] for item in cooldown["recent_transitions"]] == ["entered", "released", "reentered"]
    validation = validate_llm_provider_diagnostics_summary(summary)
    assert validation.ok, validation.issues
    broken = dict(summary, provider_quarantine_cooldown={"schema": "nope"})
    codes = {issue.code for issue in validate_llm_provider_diagnostics_summary(broken).issues}
    assert "invalid_provider_quarantine_cooldown" in codes


# ---------------------------------------------------------------------------
# Default behaviour is byte-identical


def test_records_without_failures_match_golden_from_main():
    golden = ensemble_golden.GOLDEN_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert ensemble_golden.golden_text() == golden


# ---------------------------------------------------------------------------
# Configuration


def test_parse_cooldowns_validates_shape_and_thresholds():
    assert parse_quarantine_cooldowns(None, thresholds={}) == {}
    specs = parse_quarantine_cooldowns({"mutation": {"base_calls": 2}}, thresholds={"mutation": 1})
    assert specs == {"mutation": CooldownSpec(2, 2)}
    bad = [
        ({"mutation": {"base_calls": 2}}, {}),
        ({"mutation": {"base_calls": 0}}, {"mutation": 1}),
        ({"mutation": {"base_calls": 4, "max_calls": 2}}, {"mutation": 1}),
        ({"mutation": {"base_calls": 2, "jitter": 1}}, {"mutation": 1}),
        ({"mutation": {"base_calls": True}}, {"mutation": 1}),
        (["mutation"], {"mutation": 1}),
    ]
    for raw, thresholds in bad:
        with pytest.raises(QuarantineCooldownError):
            parse_quarantine_cooldowns(raw, thresholds=thresholds)


def test_cooldown_level_is_capped_without_overflow():
    cooldown = QuarantineCooldown({"mutation": CooldownSpec(3, 1000)})
    for _ in range(60):
        cooldown.quarantine("mutation", 0)
        cooldown._backends["mutation"][0].probation = True  # force repeated re-entry
    assert cooldown.specs["mutation"].cooldown_for(10_000) == 1000


def _codex_specs(count: int) -> list[dict]:
    return [{"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"}] * count


def test_config_validates_cooldown_and_build_llm_wires_it():
    config = Config(
        backends=_codex_specs(2),
        llm_role_failure_quarantine_after={"mutation": 2},
        llm_role_quarantine_cooldown={"mutation": {"base_calls": 2, "max_calls": 8}},
    )
    assert config.llm_role_quarantine_cooldown == {"mutation": {"base_calls": 2, "max_calls": 8}}
    assert Config(backends=_codex_specs(1)).llm_role_quarantine_cooldown == {}
    with pytest.raises(ConfigError, match="matching role_failure_quarantine_after"):
        Config(backends=_codex_specs(1), llm_role_quarantine_cooldown={"mutation": {"base_calls": 1}})
    from libreevolve.llm.ensemble import build_llm

    ensemble = build_llm(config)
    assert ensemble.scheduler_state["provider_quarantine_cooldown_state"]["cooldowns"] == {
        "mutation": {"base_calls": 2, "max_calls": 8}
    }
