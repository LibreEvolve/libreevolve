"""Pure, assumption-driven preflight projections; no runtime objects are built.

Each proposal is assumed to consume one evaluation and one mutation call;
optional roles supply integer calls per proposal. Calls are allocated in the
order mutation, critique, feedback. One provider attempt per call is assumed.
Minimum is zero proposals, expected is half the planned proposals rounded up,
and worst is all planned proposals. These are scenarios, not statistical
confidence bounds or guarantees. Failed proposals, retries, parallelism,
startup, scheduling and other overhead can change actual consumption.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
from sys import float_info
from typing import Mapping

from libreevolve.core.config import Config


@dataclass(frozen=True)
class RoleAssumptions:
    """Extra prompt tokens beyond seed and context, completion tokens, seconds."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    seconds: float | None = None
    calls_per_proposal: int = 1


@dataclass(frozen=True)
class Pricing:
    """Explicit USD per million tokens; OAuth subscription cost is unknowable."""

    kind: str
    input_per_million: float | None = None
    output_per_million: float | None = None


def _number(value: object, name: str, *, integer: bool = False) -> None:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (integer and not isinstance(value, int))
            or (isinstance(value, float) and not math.isfinite(value)) or value < 0):
        raise ValueError(f"{name} must be a finite non-negative {'integer' if integer else 'number'}")


def _finite_total(total: Fraction, field: str) -> float:
    if total > float_info.max:
        raise ValueError(f"{field} exceeds the finite float range")
    return float(total)


def estimate(config: Config, *, seed_tokens: int, context_tokens: int,
             seed_count: int, roles: Mapping[str, RoleAssumptions],
             pricing: Pricing | None = None,
             evaluation_seconds: float | None = None,
             feedback_labels: tuple[str, ...] | None = None) -> dict:
    """Project a validated Config and caller-supplied local sizes and assumptions.

    The evaluation ceiling clips this model under its one-evaluation-per-proposal
    assumption, not the number of attempted mutations in a real run. Time is a
    serial sum of projected model calls and seed/candidate evaluations, excluding
    all other overhead. Configured time, token and cost limits are reported,
    but do not clamp projections: they may stop work or overshoot in flight.
    Enabled compute-budget limits are reported under limits["compute_budget"];
    only max_provider_attempts clips calls, assuming one attempt per call.
    Other compute limits are not modeled. An absent or disabled budget is None.
    Feedback labels are grader names in call order, one per assumed feedback
    call per proposal. Wildcard feedback limits share a counter across graders;
    the feedback route limit also applies to the whole family. If exact grader
    limits exist without labels, affected scenarios are unknown. Positive
    evaluator counter limits are reported but not modeled: their consumption
    per evaluation is unknown. Zero counters prevent any evaluation or proposal.
    Missing assumptions propagate as None and are listed per scenario.
    Only explicit metered pricing permits a cost estimate, even for zero calls.
    Known costs and elapsed times outside the finite float range raise ValueError.
    Meta-prompt evolution is not modeled and enabled configurations are rejected.
    """
    if config.meta_prompt_interval:
        raise ValueError("meta_prompt_interval must be zero: meta-prompt evolution is not supported by the estimator")
    for name, value in (("seed_tokens", seed_tokens), ("context_tokens", context_tokens),
                        ("seed_count", seed_count)):
        _number(value, name, integer=True)
    if evaluation_seconds is not None:
        _number(evaluation_seconds, "evaluation_seconds")
    if not set(roles) <= {"mutation", "critique", "feedback"} or "mutation" not in roles:
        raise ValueError("roles must include mutation and may include critique and feedback")
    for name, role in roles.items():
        for field in ("prompt_tokens", "completion_tokens", "seconds", "calls_per_proposal"):
            value = getattr(role, field)
            if value is not None:
                _number(value, f"{name}.{field}", integer=field != "seconds")
        if role.calls_per_proposal is None or (name == "mutation" and role.calls_per_proposal != 1):
            raise ValueError("mutation requires one call per proposal; role call counts are required")
    if feedback_labels is not None:
        if ("feedback" not in roles or len(feedback_labels) != roles["feedback"].calls_per_proposal
                or any(not isinstance(name, str) or not name or ":" in name or "*" in name
                       for name in feedback_labels)):
            raise ValueError("feedback_labels must contain one grader name per feedback call")
    if pricing is not None:
        if pricing.kind not in {"metered", "oauth_subscription"}:
            raise ValueError("unknown pricing kind")
        for field in ("input_per_million", "output_per_million"):
            value = getattr(pricing, field)
            if value is not None:
                _number(value, f"pricing.{field}")

    names = [name for name in ("mutation", "critique", "feedback") if name in roles]
    evaluator_counters = ("max_evaluator_subprocess_attempts", "max_evaluator_stage_samples",
                          "max_evaluator_retry_attempts", "max_evaluator_timeouts",
                          "max_evaluator_sample_budget_exhaustions",
                          "max_evaluator_stage_budget_exhaustions")
    stopped = any(getattr(config, name) == 0 for name in evaluator_counters)
    seed_evaluations = 0 if stopped else seed_count
    if config.max_evaluations is not None:
        seed_evaluations = min(seed_evaluations, config.max_evaluations)
    capacity = 0 if stopped else config.max_generations * config.proposals_per_generation
    if config.max_evaluations is not None:
        capacity = min(capacity, max(0, config.max_evaluations - seed_count))
    limits = {name: getattr(config, name) for name in (
        "max_generations", "proposals_per_generation", "max_evaluations", "max_llm_calls",
        "max_llm_provider_attempts", "max_llm_tokens", "max_llm_cost_microusd",
        "max_llm_seconds", "max_runtime_seconds", "max_evaluator_seconds", *evaluator_counters)}
    limits["llm_role_route_call_limits"] = {name: route["max_calls"] for name, route in config.llm_role_routes.items()
                                             if route.get("max_calls") is not None}
    limits["llm_role_call_limits"] = dict(config.llm_role_call_limits)
    limits["llm_role_provider_attempt_limits"] = dict(config.llm_role_provider_attempt_limits)
    limits["llm_role_token_limits"] = dict(config.llm_role_token_limits)
    limits["llm_role_cost_microusd_limits"] = dict(config.llm_role_cost_microusd_limits)
    limits["llm_role_seconds_limits"] = dict(config.llm_role_seconds_limits)
    compute_limits = (dict(config.compute_budget["limits"])
                      if config.compute_budget and config.compute_budget["enabled"] else None)
    limits["compute_budget"] = compute_limits

    # Pick an anonymous role that cannot accidentally match a configured exact
    # grader scope. It still matches the shared feedback wildcard.
    anonymous = "feedback:unknown"
    while any(anonymous in budgets for budgets in (config.llm_role_call_limits,
                                                    config.llm_role_provider_attempt_limits)):
        anonymous += "_"
    scenarios = {}
    for label, target in (("minimum", 0), ("expected", (capacity + 1) // 2), ("worst", capacity)):
        calls = {name: 0 for name in names}
        total = 0
        logical_calls: dict[str, int] = {}
        proposals = 0
        global_caps = [x for x in (config.max_llm_calls, config.max_llm_provider_attempts,
                                    compute_limits["max_provider_attempts"] if compute_limits else None)
                       if x is not None]
        global_cap = min(global_caps) if global_caps else None
        for _ in range(target):
            mutation_caps = [d["mutation"] for d in (config.llm_role_call_limits,
                              config.llm_role_provider_attempt_limits,
                              limits["llm_role_route_call_limits"]) if "mutation" in d]
            if (global_cap is not None and total >= global_cap) or (mutation_caps and calls["mutation"] >= min(mutation_caps)):
                break
            proposals += 1
            for name in names:
                if name == "feedback" and feedback_labels is not None:
                    logical_roles = (f"feedback:{grader}" for grader in feedback_labels)
                else:
                    repeated_role = anonymous if name == "feedback" else name
                    logical_roles = (repeated_role for _ in range(roles[name].calls_per_proposal))
                for logical_role in logical_roles:
                    route_cap = limits["llm_role_route_call_limits"].get(name)
                    if route_cap is not None and calls[name] >= route_cap:
                        break
                    if global_cap is not None and total >= global_cap:
                        break
                    blocked = False
                    for budgets in (config.llm_role_call_limits,
                                    config.llm_role_provider_attempt_limits):
                        for scope, limit in budgets.items():
                            matches = (logical_role.startswith(scope[:-1]) if scope.endswith(":*")
                                       else logical_role == scope)
                            if matches:
                                used = sum(count for role, count in logical_calls.items()
                                           if (role.startswith(scope[:-1]) if scope.endswith(":*")
                                               else role == scope))
                                if used >= limit:
                                    blocked = True
                                    break
                        if blocked:
                            break
                    if blocked:
                        # Only labelled feedback can switch scopes within a role.
                        if name != "feedback" or feedback_labels is None:
                            break
                        continue
                    calls[name] += 1
                    logical_calls[logical_role] = logical_calls.get(logical_role, 0) + 1
                    total += 1
        missing = []
        prompt = completion = 0
        # Keep weighted totals exact until the scenario results are known.
        duration = Fraction()
        for name, count in calls.items():
            if not count:
                continue
            role = roles[name]
            for field in ("prompt_tokens", "completion_tokens", "seconds"):
                if getattr(role, field) is None:
                    missing.append(f"{name}.{field}")
            if role.prompt_tokens is not None:
                prompt += count * (seed_tokens + context_tokens + role.prompt_tokens)
            if role.completion_tokens is not None:
                completion += count * role.completion_tokens
            if role.seconds is not None:
                duration += count * Fraction(role.seconds)
        prompt_total = None if any(x.endswith('.prompt_tokens') for x in missing) else prompt
        completion_total = None if any(x.endswith('.completion_tokens') for x in missing) else completion
        if seed_evaluations + proposals and evaluation_seconds is None:
            missing.append("evaluation_seconds")
        elif evaluation_seconds is not None:
            duration += (seed_evaluations + proposals) * Fraction(evaluation_seconds)
        elapsed_total = (
            None if any(x.endswith('.seconds') or x == 'evaluation_seconds' for x in missing)
            else duration
        )
        cost_total = None
        if pricing is None or pricing.kind == "metered":
            if total:
                if pricing is None or pricing.input_per_million is None:
                    missing.append("pricing.input_per_million")
                if pricing is None or pricing.output_per_million is None:
                    missing.append("pricing.output_per_million")
            if total == 0 and pricing is not None:
                cost_total = Fraction()
            elif (prompt_total is not None and completion_total is not None and pricing is not None
                  and pricing.input_per_million is not None and pricing.output_per_million is not None):
                cost_total = (
                    prompt_total * Fraction(pricing.input_per_million)
                    + completion_total * Fraction(pricing.output_per_million)
                ) / 1_000_000
        unresolved = (feedback_labels is None and calls.get("feedback", 0) > 0
                      and any(scope.startswith("feedback:") and not scope.endswith(":*")
                              for budgets in (config.llm_role_call_limits,
                                              config.llm_role_provider_attempt_limits)
                              for scope in budgets))
        if unresolved:
            missing.append("feedback_labels")
            proposals = None
            calls = {name: None for name in calls}
            prompt_total = completion_total = cost_total = elapsed_total = None
        cost = None if cost_total is None else _finite_total(cost_total, f"{label}.cost_usd")
        elapsed = None if elapsed_total is None else _finite_total(elapsed_total, f"{label}.elapsed_seconds")
        status = "estimated" if cost is not None else "cost_unknown"
        scenarios[label] = {"proposals": proposals, "calls": calls, "prompt_tokens": prompt_total,
                            "completion_tokens": completion_total, "cost_usd": cost,
                            "cost_status": status, "elapsed_seconds": elapsed,
                            "missing_inputs": missing}
    return {"kind": "analytical_projection", "limits": limits, "scenarios": scenarios}
