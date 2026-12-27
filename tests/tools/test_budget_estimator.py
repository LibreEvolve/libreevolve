from dataclasses import replace

import pytest

from libreevolve.core.config import Config
from libreevolve.tools.budget_estimator import RoleAssumptions, Pricing, estimate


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


def test_missing_prices_and_assumptions_are_not_zero():
    result = estimate(Config(), seed_tokens=10, context_tokens=0, seed_count=1,
                      roles={"mutation": RoleAssumptions()}, pricing=Pricing("metered"))
    scenario = result["scenarios"]["worst"]
    assert scenario["prompt_tokens"] is None
    assert scenario["cost_usd"] is None
    assert scenario["elapsed_seconds"] is None
    assert "mutation.prompt_tokens" in scenario["missing_inputs"]
    assert "pricing.input_per_million" in scenario["missing_inputs"]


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
