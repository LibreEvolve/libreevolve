from dataclasses import replace
import json

import pytest

from libreevolve.core.config import Config
from libreevolve.tools.budget_estimator import RoleAssumptions, Pricing, estimate


@pytest.mark.parametrize("attempts,top_cap,expected_calls,expected_proposals", [
    (0, 10, {"mutation": 0, "critique": 0}, 0),
    (3, 10, {"mutation": 2, "critique": 1}, 2),
    (10, 2, {"mutation": 1, "critique": 1}, 1),
])
def test_compute_budget_attempt_cap_and_report(attempts, top_cap, expected_calls, expected_proposals):
    config = Config(max_generations=4, proposals_per_generation=1, max_evaluations=10,
                    max_llm_calls=top_cap, compute_budget={"enabled": True, "limits": {
                        "max_provider_attempts": attempts, "max_tokens": 0,
                        "max_cost_microusd": 12, "max_compute_hours": 2}})
    role = RoleAssumptions(1, 1, 1)
    result = estimate(config, seed_tokens=0, context_tokens=0, seed_count=1,
                      roles={"mutation": role, "critique": role})
    assert result["limits"]["compute_budget"] == config.compute_budget["limits"]
    assert result["scenarios"]["worst"]["calls"] == expected_calls
    assert result["scenarios"]["worst"]["proposals"] == expected_proposals
    result["limits"]["compute_budget"]["max_tokens"] = 99
    assert config.compute_budget["limits"]["max_tokens"] == 0


@pytest.mark.parametrize("budget", [None, {"enabled": False}])
def test_inactive_compute_budget_does_not_limit_calls(budget):
    result = estimate(Config(compute_budget=budget), seed_tokens=0, context_tokens=0,
                      seed_count=1, roles={"mutation": RoleAssumptions(1, 1, 1)})
    assert result["limits"]["compute_budget"] is None
    assert result["scenarios"]["worst"]["calls"]["mutation"] == 3


@pytest.mark.parametrize("call_cap", [3, 10])
@pytest.mark.parametrize("interval", [1, 2])
def test_meta_prompt_evolution_is_rejected(call_cap, interval):
    config = Config(max_generations=3, proposals_per_generation=1,
                    max_llm_calls=call_cap, max_llm_provider_attempts=10,
                    meta_prompt_interval=interval)
    with pytest.raises(ValueError, match="meta_prompt_interval.*not supported"):
        estimate(config, seed_tokens=0, context_tokens=0, seed_count=1,
                 roles={"mutation": RoleAssumptions(1, 1, 1)})


def test_hand_calculated_metered_scenarios():
    config = Config(max_generations=2, proposals_per_generation=2,
                    max_evaluations=5, max_llm_calls=20,
                    max_llm_provider_attempts=20)
    role = RoleAssumptions(prompt_tokens=10, completion_tokens=5, seconds=2)
    result = estimate(config, seed_tokens=20, context_tokens=10, seed_count=1,
                      roles={"mutation": role}, pricing=Pricing("metered", 2, 4),
                      evaluation_seconds=0)
    assert result["scenarios"]["minimum"]["proposals"] == 0
    expected = result["scenarios"]["expected"]
    assert expected["proposals"] == 2
    assert expected["prompt_tokens"] == 80
    assert expected["completion_tokens"] == 10
    assert expected["cost_usd"] == pytest.approx(0.0002)
    assert expected["elapsed_seconds"] == 4
    assert result["scenarios"]["worst"]["proposals"] == 4
    assert result["kind"] == "analytical_projection"


def test_large_price_is_scaled_without_overflow():
    result = estimate(
        Config(max_generations=1, proposals_per_generation=1),
        seed_tokens=1,
        context_tokens=0,
        seed_count=1,
        roles={"mutation": RoleAssumptions(1, 0, 0)},
        pricing=Pricing("metered", 1e308, 0),
        evaluation_seconds=0,
    )

    worst = result["scenarios"]["worst"]
    assert worst["calls"] == {"mutation": 1}
    assert worst["prompt_tokens"] == 2
    assert worst["cost_usd"] == pytest.approx(2e302)
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize("input_price,expected_cost", [(0.0, 0.0), (1e-200, 1e194)])
def test_large_token_counts_remain_exact(input_price, expected_cost):
    token_count = 10**400
    result = estimate(
        Config(max_generations=1, proposals_per_generation=1),
        seed_tokens=token_count,
        context_tokens=1,
        seed_count=1,
        roles={"mutation": RoleAssumptions(2, token_count, 0)},
        pricing=Pricing("metered", input_price, 0.0),
        evaluation_seconds=0,
    )

    worst = result["scenarios"]["worst"]
    assert worst["prompt_tokens"] == token_count + 3
    assert worst["completion_tokens"] == token_count
    assert worst["cost_usd"] == pytest.approx(expected_cost, abs=0)
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_zero_evaluation_duration_with_large_seed_count():
    seed_count = 10**400
    result = estimate(
        Config(max_evaluations=seed_count, max_llm_calls=0),
        seed_tokens=0,
        context_tokens=0,
        seed_count=seed_count,
        roles={"mutation": RoleAssumptions()},
        evaluation_seconds=0.0,
    )

    assert all(scenario["elapsed_seconds"] == 0 for scenario in result["scenarios"].values())
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize("optional_role", ["critique", "feedback"])
@pytest.mark.parametrize("cap", ["global", "role"])
def test_large_requested_role_count_respects_call_cap(optional_role, cap):
    scope = "feedback:*" if optional_role == "feedback" else optional_role
    global_cap = 3 if cap == "global" else 10
    result = estimate(
        Config(
            max_generations=1,
            proposals_per_generation=1,
            max_llm_calls=global_cap,
            max_llm_provider_attempts=global_cap,
            llm_role_call_limits={scope: 2} if cap == "role" else {},
        ),
        seed_tokens=0,
        context_tokens=0,
        seed_count=0,
        roles={
            "mutation": RoleAssumptions(1, 1, 0),
            optional_role: RoleAssumptions(1, 1, 0, calls_per_proposal=10**400),
        },
        pricing=Pricing("metered", 0, 0),
        evaluation_seconds=0,
    )

    worst = result["scenarios"]["worst"]
    assert worst["calls"] == {"mutation": 1, optional_role: 2}
    assert worst["prompt_tokens"] == worst["completion_tokens"] == 3
    assert worst["elapsed_seconds"] == 0
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize(
    "prompt_tokens,completion_tokens",
    [(2_000_000, 0), (1_000_000, 1_000_000)],
)
def test_cost_above_finite_range_is_rejected(prompt_tokens, completion_tokens):
    with pytest.raises(ValueError, match=r"\bcost_usd\b"):
        estimate(
            Config(max_generations=1, proposals_per_generation=1),
            seed_tokens=0,
            context_tokens=0,
            seed_count=1,
            roles={"mutation": RoleAssumptions(prompt_tokens, completion_tokens, 0)},
            pricing=Pricing("metered", 1e308, 1e308),
            evaluation_seconds=0,
        )


@pytest.mark.parametrize("call_seconds,evaluation_seconds", [(1e308, 0), (5e307, 5e307)])
def test_elapsed_total_above_finite_range_is_rejected(call_seconds, evaluation_seconds):
    with pytest.raises(ValueError, match=r"\belapsed_seconds\b"):
        estimate(
            Config(max_generations=2, proposals_per_generation=1),
            seed_tokens=0,
            context_tokens=0,
            seed_count=0,
            roles={"mutation": RoleAssumptions(1, 1, call_seconds)},
            evaluation_seconds=evaluation_seconds,
        )


def test_missing_timing_keeps_elapsed_unknown_with_large_known_duration():
    result = estimate(
        Config(max_generations=2, proposals_per_generation=1),
        seed_tokens=0,
        context_tokens=0,
        seed_count=0,
        roles={
            "mutation": RoleAssumptions(0, 0, 1e308),
            "critique": RoleAssumptions(0, 0),
        },
        evaluation_seconds=0,
    )

    worst = result["scenarios"]["worst"]
    assert worst["calls"] == {"mutation": 2, "critique": 1}
    assert worst["elapsed_seconds"] is None
    assert "critique.seconds" in worst["missing_inputs"]
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_unresolved_feedback_keeps_large_totals_unknown():
    result = estimate(
        Config(
            max_generations=1,
            proposals_per_generation=1,
            llm_role_call_limits={"feedback:grader": 0},
        ),
        seed_tokens=0,
        context_tokens=0,
        seed_count=1,
        roles={
            "mutation": RoleAssumptions(2_000_000, 0, 1e308),
            "feedback": RoleAssumptions(0, 0, 0),
        },
        pricing=Pricing("metered", 1e308, 0),
        evaluation_seconds=5e307,
    )

    worst = result["scenarios"]["worst"]
    assert worst["calls"] == {"mutation": None, "feedback": None}
    assert worst["elapsed_seconds"] is None
    assert worst["cost_usd"] is None
    assert "feedback_labels" in worst["missing_inputs"]
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_missing_prices_and_assumptions_are_not_zero():
    result = estimate(Config(), seed_tokens=10, context_tokens=0, seed_count=1,
                      roles={"mutation": RoleAssumptions()}, pricing=Pricing("metered"))
    scenario = result["scenarios"]["worst"]
    assert scenario["prompt_tokens"] is None
    assert scenario["cost_usd"] is None
    assert scenario["elapsed_seconds"] is None
    assert "mutation.prompt_tokens" in scenario["missing_inputs"]
    assert "pricing.input_per_million" in scenario["missing_inputs"]


@pytest.mark.parametrize("config", [Config(), Config(max_llm_calls=0)])
def test_omitted_pricing_keeps_subscription_cost_unknown(config):
    scenarios = estimate(config, seed_tokens=0, context_tokens=0, seed_count=1,
                         roles={"mutation": RoleAssumptions(1, 1, 1)},
                         evaluation_seconds=0)["scenarios"]
    assert scenarios["minimum"]["calls"]["mutation"] == 0
    for scenario in scenarios.values():
        assert scenario["cost_usd"] is None
        assert scenario["cost_status"] == "cost_unknown"


def test_zero_metered_calls_cost_zero_without_rates():
    minimum = estimate(Config(), seed_tokens=0, context_tokens=0, seed_count=1,
                       roles={"mutation": RoleAssumptions()}, pricing=Pricing("metered"),
                       evaluation_seconds=0)["scenarios"]["minimum"]
    assert minimum["cost_usd"] == 0.0
    assert minimum["cost_status"] == "estimated"
    assert minimum["missing_inputs"] == []


def test_oauth_never_reports_a_price():
    result = estimate(Config(), seed_tokens=0, context_tokens=0, seed_count=1,
                      roles={"mutation": RoleAssumptions(1, 1, 1)},
                      pricing=Pricing("oauth_subscription", 1, 1))
    assert all(s["cost_status"] == "cost_unknown" and s["cost_usd"] is None
               for s in result["scenarios"].values())


def test_generation_evaluation_and_call_clipping_optional_roles():
    config = Config(max_generations=10, proposals_per_generation=3,
                    max_evaluations=5, max_llm_calls=5, max_llm_provider_attempts=10)
    role = RoleAssumptions(0, 1, 1)
    result = estimate(config, seed_tokens=1, context_tokens=1, seed_count=2,
                      roles={"mutation": role, "critique": replace(role, calls_per_proposal=1),
                             "feedback": replace(role, calls_per_proposal=1)})
    worst = result["scenarios"]["worst"]
    assert worst["proposals"] == 2
    assert worst["calls"] == {"mutation": 2, "critique": 2, "feedback": 1}
    assert result["limits"]["max_evaluations"] == 5
    assert "feedback" not in estimate(config, seed_tokens=1, context_tokens=1, seed_count=2,
                                       roles={"mutation": role})["scenarios"]["worst"]["calls"]


def test_role_limit_and_no_calls_need_no_assumptions():
    config = Config(max_llm_calls=0, llm_role_call_limits={"mutation": 0})
    scenario = estimate(config, seed_tokens=1, context_tokens=2, seed_count=1,
                        roles={"mutation": RoleAssumptions()}, evaluation_seconds=0)["scenarios"]["worst"]
    assert scenario["proposals"] == 0
    assert scenario["prompt_tokens"] == 0
    assert scenario["elapsed_seconds"] == 0


@pytest.mark.parametrize("role", [RoleAssumptions(-1, 1, 1), RoleAssumptions(1, 1, float('nan')),
                                  RoleAssumptions(1, 1, 1, -1)])
def test_invalid_assumptions_rejected(role):
    with pytest.raises(ValueError):
        estimate(Config(), seed_tokens=1, context_tokens=1, seed_count=1,
                 roles={"mutation": role})


def test_route_and_provider_attempt_limits_clip_calls():
    config = Config(max_generations=5, proposals_per_generation=1, max_evaluations=10,
                    max_llm_calls=10, max_llm_provider_attempts=10,
                    llm_role_routes={"mutation": {"backends": [0], "max_calls": 2}},
                    llm_role_provider_attempt_limits={"critique": 1})
    role = RoleAssumptions(1, 1, 1)
    result = estimate(config, seed_tokens=0, context_tokens=0, seed_count=1,
                      roles={"mutation": role, "critique": role}, evaluation_seconds=1)
    assert result["scenarios"]["worst"]["calls"] == {"mutation": 2, "critique": 1}
    assert result["scenarios"]["worst"]["proposals"] == 2
    assert result["scenarios"]["worst"]["elapsed_seconds"] == 6


@pytest.mark.parametrize("field", ["llm_role_call_limits", "llm_role_provider_attempt_limits"])
def test_feedback_wildcard_bare_and_exact_limits(field):
    role = RoleAssumptions(0, 0, 0)
    roles = {"mutation": role, "feedback": replace(role, calls_per_proposal=2)}
    def run(limits, labels=("a", "b"), route=None):
        config = Config(max_generations=3, proposals_per_generation=1,
                        max_llm_calls=20, max_llm_provider_attempts=20,
                        llm_role_routes=route or {}, **{field: limits})
        return estimate(config, seed_tokens=0, context_tokens=0, seed_count=0,
                        roles=roles, feedback_labels=labels, evaluation_seconds=0)["scenarios"]["worst"]

    assert run({"feedback:*": 0})["calls"]["feedback"] == 0
    assert run({"feedback": 0})["calls"]["feedback"] == 6
    assert run({"feedback:a": 1, "feedback:*": 3})["calls"]["feedback"] == 3
    assert run({}, route={"feedback": {"backends": [0], "max_calls": 3}})["calls"]["feedback"] == 3
    unresolved = run({"feedback:a": 0}, labels=None)
    assert unresolved["calls"]["feedback"] is None
    assert unresolved["proposals"] is None
    assert unresolved["prompt_tokens"] is None
    assert "feedback_labels" in unresolved["missing_inputs"]
    assert "feedback_labels" in run({"feedback:unknown": 0}, labels=None)["missing_inputs"]
    assert run({"feedback:*": 0}, labels=None)["calls"]["feedback"] == 0


def test_feedback_labels_must_match_assumed_calls():
    with pytest.raises(ValueError, match="feedback_labels"):
        estimate(Config(), seed_tokens=0, context_tokens=0, seed_count=0,
                 roles={"mutation": RoleAssumptions(), "feedback": RoleAssumptions()},
                 feedback_labels=("a", "b"))


@pytest.mark.parametrize("cap,seconds,expected,missing", [(1, 5, 5, False), (0, None, 0, False)])
def test_seed_evaluations_respect_cap(cap, seconds, expected, missing):
    result = estimate(Config(max_evaluations=cap), seed_tokens=0, context_tokens=0,
                      seed_count=2, roles={"mutation": RoleAssumptions()},
                      evaluation_seconds=seconds)
    for scenario in result["scenarios"].values():
        assert scenario["proposals"] == 0
        assert scenario["elapsed_seconds"] == expected
        assert ("evaluation_seconds" in scenario["missing_inputs"]) == missing


@pytest.mark.parametrize("field", ["max_evaluator_subprocess_attempts", "max_evaluator_stage_samples",
                                   "max_evaluator_retry_attempts", "max_evaluator_timeouts",
                                   "max_evaluator_sample_budget_exhaustions",
                                   "max_evaluator_stage_budget_exhaustions"])
@pytest.mark.parametrize("limit", [0, 2])
def test_evaluator_counter_limits_are_reported_and_zero_stops_work(field, limit):
    result = estimate(Config(**{field: limit}), seed_tokens=0, context_tokens=0,
                      seed_count=1, roles={"mutation": RoleAssumptions(0, 0, 0)},
                      evaluation_seconds=5)
    assert result["limits"][field] == limit
    worst = result["scenarios"]["worst"]
    if limit == 0:
        assert worst["proposals"] == 0
        assert worst["elapsed_seconds"] == 0
        assert "evaluation_seconds" not in worst["missing_inputs"]
        without_time = estimate(Config(**{field: 0}), seed_tokens=0, context_tokens=0,
                                seed_count=1, roles={"mutation": RoleAssumptions()})
        assert without_time["scenarios"]["worst"]["elapsed_seconds"] == 0
        assert "evaluation_seconds" not in without_time["scenarios"]["worst"]["missing_inputs"]
    else:
        assert worst["proposals"] > 0
        assert worst["elapsed_seconds"] > 0
