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
import math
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
            or not math.isfinite(value) or value < 0):
        raise ValueError(f"{name} must be a finite non-negative {'integer' if integer else 'number'}")


def estimate(config: Config, *, seed_tokens: int, context_tokens: int,
             seed_count: int, roles: Mapping[str, RoleAssumptions],
             pricing: Pricing | None = None,
             evaluation_seconds: float | None = None) -> dict:
    """Project a validated Config and caller-supplied local sizes and assumptions.

    The evaluation ceiling clips this model under its one-evaluation-per-proposal
    assumption, not the number of attempted mutations in a real run. Time is a
    serial sum of projected model calls and seed/candidate evaluations, excluding
    all other overhead. Configured time, token and cost limits are reported,
    but do not clamp projections: they may stop work or overshoot in flight.
    Missing assumptions propagate as None and are listed per scenario.
    """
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
    if pricing is not None:
        if pricing.kind not in {"metered", "oauth_subscription"}:
            raise ValueError("unknown pricing kind")
        for field in ("input_per_million", "output_per_million"):
            value = getattr(pricing, field)
            if value is not None:
                _number(value, f"pricing.{field}")

    names = [name for name in ("mutation", "critique", "feedback") if name in roles]
    capacity = config.max_generations * config.proposals_per_generation
    if config.max_evaluations is not None:
        capacity = min(capacity, max(0, config.max_evaluations - seed_count))
    limits = {name: getattr(config, name) for name in (
        "max_generations", "proposals_per_generation", "max_evaluations", "max_llm_calls",
        "max_llm_provider_attempts", "max_llm_tokens", "max_llm_cost_microusd",
        "max_llm_seconds", "max_runtime_seconds", "max_evaluator_seconds")}
    limits["llm_role_route_call_limits"] = {name: route["max_calls"] for name, route in config.llm_role_routes.items()
                                             if route.get("max_calls") is not None}
    limits["llm_role_call_limits"] = dict(config.llm_role_call_limits)
    limits["llm_role_provider_attempt_limits"] = dict(config.llm_role_provider_attempt_limits)
    limits["llm_role_token_limits"] = dict(config.llm_role_token_limits)
    limits["llm_role_cost_microusd_limits"] = dict(config.llm_role_cost_microusd_limits)
    limits["llm_role_seconds_limits"] = dict(config.llm_role_seconds_limits)

    scenarios = {}
    for label, target in (("minimum", 0), ("expected", (capacity + 1) // 2), ("worst", capacity)):
        calls = {name: 0 for name in names}
        total = 0
        proposals = 0
        global_caps = [x for x in (config.max_llm_calls, config.max_llm_provider_attempts) if x is not None]
        global_cap = min(global_caps) if global_caps else None
        for _ in range(target):
            mutation_caps = [d["mutation"] for d in (config.llm_role_call_limits,
                              config.llm_role_provider_attempt_limits,
                              limits["llm_role_route_call_limits"]) if "mutation" in d]
            if (global_cap is not None and total >= global_cap) or (mutation_caps and calls["mutation"] >= min(mutation_caps)):
                break
            proposals += 1
            for name in names:
                role_caps = [d[name] for d in (config.llm_role_call_limits,
                             config.llm_role_provider_attempt_limits,
                             limits["llm_role_route_call_limits"]) if name in d]
                count = roles[name].calls_per_proposal
                if role_caps:
                    count = min(count, max(0, min(role_caps) - calls[name]))
                if global_cap is not None:
                    count = min(count, max(0, global_cap - total))
                calls[name] += count
                total += count
        missing = []
        prompt = completion = duration = 0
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
                duration += count * role.seconds
        prompt_total = None if any(x.endswith('.prompt_tokens') for x in missing) else prompt
        completion_total = None if any(x.endswith('.completion_tokens') for x in missing) else completion
        if seed_count + proposals and evaluation_seconds is None:
            missing.append("evaluation_seconds")
        elif evaluation_seconds is not None:
            duration += (seed_count + proposals) * evaluation_seconds
        elapsed = None if any(x.endswith('.seconds') or x == 'evaluation_seconds' for x in missing) else duration
        cost = None
        if pricing is not None and pricing.kind == "oauth_subscription":
            status = "cost_unknown"
        else:
            status = "estimated"
            if total:
                if pricing is None or pricing.input_per_million is None:
                    missing.append("pricing.input_per_million")
                if pricing is None or pricing.output_per_million is None:
                    missing.append("pricing.output_per_million")
            if total == 0:
                cost = 0.0
            elif (prompt_total is not None and completion_total is not None and pricing is not None
                  and pricing.input_per_million is not None and pricing.output_per_million is not None):
                cost = (prompt_total * pricing.input_per_million + completion_total * pricing.output_per_million) / 1_000_000
            else:
                status = "cost_unknown"
        scenarios[label] = {"proposals": proposals, "calls": calls, "prompt_tokens": prompt_total,
                            "completion_tokens": completion_total, "cost_usd": cost,
                            "cost_status": status, "elapsed_seconds": elapsed,
                            "missing_inputs": missing}
    return {"kind": "analytical_projection", "limits": limits, "scenarios": scenarios}
