"""Per-call usage provenance: provider-reported vs locally estimated vs unknown.

Every LLM call record carries an additive ``usage_provenance`` field built by
:func:`usage_provenance_record`. It labels token usage and cost with one of
three bases and never substitutes an estimate for real provider usage:

``provider_reported``
    The value came from the provider response (``provider_response_metadata``
    ``usage`` for tokens; a provider-reported cost only when an adapter
    supplies one, which no adapter currently does).
``locally_estimated``
    The value was computed locally: tokens from a local prompt token counter
    or the chars/4 heuristic, cost from the configured
    ``cost_usd_per_million_tokens`` price table. The estimator and price-table
    version are recorded with it.
``unknown``
    Nothing usable was reported and nothing could be estimated.

Remote billing is always reported as unknown unless the provider reported a
cost: a configured price table is not the provider's bill, and subscription
lanes (Codex OAuth) may bill nothing or something this process cannot see.

:class:`UsageProvenanceTotals` accumulates separate real, estimated and
unknown totals and states the basis the runtime budget actually enforces.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

USAGE_PROVENANCE_SCHEMA = "libreevolve.llm_usage_provenance.v1"
USAGE_PROVENANCE_SUMMARY_SCHEMA = "libreevolve.llm_usage_provenance_summary.v1"

PROVIDER_REPORTED = "provider_reported"
LOCALLY_ESTIMATED = "locally_estimated"
UNKNOWN = "unknown"
USAGE_BASES = (PROVIDER_REPORTED, LOCALLY_ESTIMATED, UNKNOWN)

CHARS_PER_TOKEN_ESTIMATOR = "chars_div_4_ceil_v1"
LOCAL_PROMPT_COUNTER_ESTIMATOR = "local_prompt_token_counter_plus_output_chars_div_4_ceil_v1"
CONFIGURED_PRICE_TABLE_VERSION = "backend_metadata_cost_per_million_tokens_v1"
CONFIGURED_PRICE_TABLE_SOURCE = "backend_metadata.cost_usd_per_million_tokens"

# What runtime budget enforcement (core/loop.py) charges per call record:
# ``usage.total_tokens`` (or input+output) and ``cost_estimate.cost_microusd``,
# which is itself derived only from provider-reported total tokens.
BUDGET_ENFORCEMENT_BASIS = {
    "policy": "runtime_budget_charges_provider_reported_tokens_v1",
    "token_budget_basis": PROVIDER_REPORTED,
    "token_budget_source": "llm_call_record.usage.total_tokens",
    "cost_budget_basis": LOCALLY_ESTIMATED,
    "cost_budget_source": "llm_call_record.cost_estimate.cost_microusd",
    "cost_budget_token_basis": PROVIDER_REPORTED,
    "cost_budget_price_table_version": CONFIGURED_PRICE_TABLE_VERSION,
    "locally_estimated_usage_charged": False,
    "unknown_usage_charged": False,
    "remote_billing_cap": "not_guaranteed",
    "notes": [
        "calls_with_unknown_or_locally_estimated_tokens_add_zero_to_token_and_cost_budgets",
        "provider_usage_without_explicit_total_tokens_adds_zero_to_token_budget",
        "cost_budget_is_a_configured_price_table_estimate_not_a_provider_bill",
        "remote_provider_or_subscription_charges_may_differ_or_be_unknown",
    ],
}


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _positive_rate(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    rate = float(value)
    if not math.isfinite(rate) or rate <= 0.0:
        return None
    return rate


def _chars_to_tokens(chars: int) -> int:
    return max(1, math.ceil(chars / 4)) if chars > 0 else 0


def _reported_tokens(usage: object) -> dict | None:
    if not isinstance(usage, Mapping):
        return None
    input_tokens = _non_negative_int(usage.get("input_tokens"))
    output_tokens = _non_negative_int(usage.get("output_tokens"))
    total_tokens = _non_negative_int(usage.get("total_tokens"))
    if input_tokens is None and output_tokens is None and total_tokens is None:
        return None
    derived = False
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
        derived = True
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "total_tokens_derived_from_input_plus_output": derived,
        "complete": total_tokens is not None,
    }


def usage_provenance_record(
    *,
    status: str,
    usage: object,
    cost_estimate: object,
    backend_metadata: object,
    prompt_chars: int,
    output_chars: int,
    prompt_provider_tokens: int | None = None,
    provider_cost_microusd: int | None = None,
) -> dict:
    """Classify one call's token and cost usage by provenance.

    ``usage`` is the validated ``provider_response_metadata.usage`` mapping and
    ``cost_estimate`` the configured-rate estimate already on the call record.
    Local token estimates are produced only for successful calls whose
    provider reported no usable usage; failed calls without usage stay
    ``unknown`` because the billed output is not observable.
    """
    reported = _reported_tokens(usage)
    estimator: str | None = None
    if reported is not None:
        token_basis = PROVIDER_REPORTED
        tokens = reported
    elif status == "ok":
        token_basis = LOCALLY_ESTIMATED
        output_estimate = _chars_to_tokens(max(0, int(output_chars)))
        input_counter = _non_negative_int(prompt_provider_tokens)
        if input_counter is not None:
            estimator = LOCAL_PROMPT_COUNTER_ESTIMATOR
            input_estimate = input_counter
        else:
            estimator = CHARS_PER_TOKEN_ESTIMATOR
            input_estimate = _chars_to_tokens(max(0, int(prompt_chars)))
        tokens = {
            "input_tokens": input_estimate,
            "output_tokens": output_estimate,
            "total_tokens": input_estimate + output_estimate,
            "total_tokens_derived_from_input_plus_output": True,
            "complete": True,
        }
    else:
        token_basis = UNKNOWN
        tokens = {
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "total_tokens_derived_from_input_plus_output": False,
            "complete": False,
        }

    rate = (
        _positive_rate(backend_metadata.get("cost_usd_per_million_tokens"))
        if isinstance(backend_metadata, Mapping)
        else None
    )
    cost_token_basis: str | None = None
    price_table: dict | None = None
    reported_cost = _non_negative_int(provider_cost_microusd)
    if reported_cost is not None:
        cost_basis = PROVIDER_REPORTED
        cost_microusd: int | None = reported_cost
    elif isinstance(cost_estimate, Mapping) and _non_negative_int(
        cost_estimate.get("cost_microusd")
    ) is not None:
        cost_basis = LOCALLY_ESTIMATED
        cost_microusd = int(cost_estimate["cost_microusd"])
        cost_token_basis = PROVIDER_REPORTED
    elif rate is not None and token_basis == LOCALLY_ESTIMATED:
        cost_basis = LOCALLY_ESTIMATED
        cost_microusd = max(0, int(round(int(tokens["total_tokens"]) * rate)))
        cost_token_basis = LOCALLY_ESTIMATED
    else:
        cost_basis = UNKNOWN
        cost_microusd = None
    if cost_basis == LOCALLY_ESTIMATED:
        price_table = {
            "source": CONFIGURED_PRICE_TABLE_SOURCE,
            "version": CONFIGURED_PRICE_TABLE_VERSION,
            "cost_usd_per_million_tokens": rate,
            "live_provider_pricing": False,
        }

    return {
        "schema": USAGE_PROVENANCE_SCHEMA,
        "token_basis": token_basis,
        "token_estimator": estimator,
        **{key: tokens[key] for key in ("input_tokens", "output_tokens", "total_tokens")},
        "total_tokens_derived_from_input_plus_output": tokens[
            "total_tokens_derived_from_input_plus_output"
        ],
        "token_usage_complete": tokens["complete"],
        "cost_basis": cost_basis,
        "cost_token_basis": cost_token_basis,
        "cost_microusd": cost_microusd,
        "price_table": price_table,
        "remote_billing": "provider_reported" if cost_basis == PROVIDER_REPORTED else UNKNOWN,
        "budget_charged_tokens": (
            tokens["total_tokens"]
            if token_basis == PROVIDER_REPORTED
            and not tokens["total_tokens_derived_from_input_plus_output"]
            else 0
        ),
        "budget_charged_cost_microusd": (
            cost_microusd
            if cost_basis == LOCALLY_ESTIMATED and cost_token_basis == PROVIDER_REPORTED
            else 0
        ),
    }


def _empty_basis_totals() -> dict[str, int]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "incomplete_token_records": 0,
    }


def _empty_cost_totals() -> dict[str, int]:
    return {"calls": 0, "cost_microusd": 0}


@dataclass
class UsageProvenanceTotals:
    """Separate real / estimated / unknown usage totals across call records."""

    tokens: dict[str, dict[str, int]] = field(
        default_factory=lambda: {basis: _empty_basis_totals() for basis in USAGE_BASES}
    )
    cost: dict[str, dict[str, int]] = field(
        default_factory=lambda: {basis: _empty_cost_totals() for basis in USAGE_BASES}
    )
    calls: int = 0
    budget_charged_tokens: int = 0
    budget_charged_cost_microusd: int = 0
    estimators: dict[str, int] = field(default_factory=dict)
    price_table_versions: dict[str, int] = field(default_factory=dict)

    def observe(self, provenance: object) -> None:
        if not isinstance(provenance, Mapping):
            return
        if provenance.get("schema") != USAGE_PROVENANCE_SCHEMA:
            return
        token_basis = provenance.get("token_basis")
        cost_basis = provenance.get("cost_basis")
        if token_basis not in USAGE_BASES or cost_basis not in USAGE_BASES:
            return
        self.calls += 1
        bucket = self.tokens[token_basis]
        bucket["calls"] += 1
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = _non_negative_int(provenance.get(key))
            if value is not None:
                bucket[key] += value
        if token_basis != UNKNOWN and provenance.get("token_usage_complete") is not True:
            bucket["incomplete_token_records"] += 1
        cost_bucket = self.cost[cost_basis]
        cost_bucket["calls"] += 1
        cost_value = _non_negative_int(provenance.get("cost_microusd"))
        if cost_value is not None:
            cost_bucket["cost_microusd"] += cost_value
        self.budget_charged_tokens += _non_negative_int(
            provenance.get("budget_charged_tokens")
        ) or 0
        self.budget_charged_cost_microusd += _non_negative_int(
            provenance.get("budget_charged_cost_microusd")
        ) or 0
        estimator = provenance.get("token_estimator")
        if isinstance(estimator, str):
            self.estimators[estimator] = self.estimators.get(estimator, 0) + 1
        price_table = provenance.get("price_table")
        if isinstance(price_table, Mapping) and isinstance(price_table.get("version"), str):
            version = price_table["version"]
            self.price_table_versions[version] = self.price_table_versions.get(version, 0) + 1

    def summary(self) -> dict:
        provider_cost_calls = self.cost[PROVIDER_REPORTED]["calls"]
        return {
            "schema": USAGE_PROVENANCE_SUMMARY_SCHEMA,
            "scope": "call_records_observed_by_this_ensemble_instance",
            "calls": self.calls,
            "tokens": {
                basis: dict(values) for basis, values in self.tokens.items()
            },
            "cost": {basis: dict(values) for basis, values in self.cost.items()},
            "token_estimators": dict(sorted(self.estimators.items())),
            "price_table_versions": dict(sorted(self.price_table_versions.items())),
            "remote_billing": (
                "provider_reported"
                if self.calls and provider_cost_calls == self.calls
                else UNKNOWN
            ),
            "budget_enforcement_basis": {
                **BUDGET_ENFORCEMENT_BASIS,
                "notes": list(BUDGET_ENFORCEMENT_BASIS["notes"]),
                "charged_tokens": self.budget_charged_tokens,
                "charged_cost_microusd": self.budget_charged_cost_microusd,
                "uncharged_locally_estimated_token_calls": self.tokens[LOCALLY_ESTIMATED][
                    "calls"
                ],
                "uncharged_unknown_token_calls": self.tokens[UNKNOWN]["calls"],
            },
        }


def validate_usage_provenance_summary(value: object) -> list[tuple[str, str]]:
    """Return ``(code, message)`` issues for a usage provenance summary.

    Rejects summaries that blur the bases (missing buckets, negative counts,
    call totals that do not add up) or overclaim billing certainty (remote
    billing reported as known without provider-reported cost on every call,
    or a guaranteed remote billing cap).
    """
    issues: list[tuple[str, str]] = []
    if not isinstance(value, Mapping):
        return [("invalid_usage_provenance", "usage_provenance must be an object")]
    if value.get("schema") != USAGE_PROVENANCE_SUMMARY_SCHEMA:
        issues.append(
            ("invalid_usage_provenance_schema", "usage_provenance schema is unsupported")
        )
    calls = value.get("calls")
    if _non_negative_int(calls) is None:
        issues.append(("invalid_usage_provenance_calls", "usage_provenance.calls must be a count"))
        calls = None
    for section, keys in (
        ("tokens", tuple(_empty_basis_totals())),
        ("cost", tuple(_empty_cost_totals())),
    ):
        buckets = value.get(section)
        if not isinstance(buckets, Mapping) or set(buckets) != set(USAGE_BASES):
            issues.append(
                (
                    f"invalid_usage_provenance_{section}",
                    f"usage_provenance.{section} must have exactly {list(USAGE_BASES)}",
                )
            )
            continue
        section_calls = 0
        for basis in USAGE_BASES:
            bucket = buckets[basis]
            if not isinstance(bucket, Mapping) or set(bucket) != set(keys) or any(
                _non_negative_int(bucket[key]) is None for key in keys
            ):
                issues.append(
                    (
                        f"invalid_usage_provenance_{section}_{basis}",
                        f"usage_provenance.{section}.{basis} must hold counts {list(keys)}",
                    )
                )
                section_calls = -1
                break
            section_calls += bucket["calls"]
        if calls is not None and section_calls >= 0 and section_calls != calls:
            issues.append(
                (
                    f"usage_provenance_{section}_calls_mismatch",
                    f"usage_provenance.{section} bucket calls must sum to calls",
                )
            )
    remote_billing = value.get("remote_billing")
    cost = value.get("cost")
    provider_cost_calls = None
    if isinstance(cost, Mapping) and isinstance(cost.get(PROVIDER_REPORTED), Mapping):
        provider_cost_calls = cost[PROVIDER_REPORTED].get("calls")
    if remote_billing not in {UNKNOWN, PROVIDER_REPORTED}:
        issues.append(
            ("invalid_usage_provenance_remote_billing", "remote_billing must be a known label")
        )
    elif remote_billing == PROVIDER_REPORTED and not (
        calls and provider_cost_calls == calls
    ):
        issues.append(
            (
                "usage_provenance_remote_billing_overclaim",
                "remote_billing may be provider_reported only when every call reported cost",
            )
        )
    basis = value.get("budget_enforcement_basis")
    if not isinstance(basis, Mapping):
        issues.append(
            (
                "missing_usage_provenance_budget_basis",
                "usage_provenance.budget_enforcement_basis must state the charged basis",
            )
        )
    else:
        if basis.get("remote_billing_cap") != "not_guaranteed":
            issues.append(
                (
                    "usage_provenance_billing_cap_overclaim",
                    "budget enforcement must not claim a guaranteed remote billing cap",
                )
            )
        for field_name in ("token_budget_basis", "cost_budget_basis"):
            if basis.get(field_name) not in USAGE_BASES:
                issues.append(
                    (
                        f"invalid_usage_provenance_{field_name}",
                        f"budget_enforcement_basis.{field_name} must name a usage basis",
                    )
                )
    return issues
