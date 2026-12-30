"""Statistical promotion gates for multi-sample cascade stages.

A gate looks at the ordered per-sample observations of one cascade stage and
returns ``promote``, ``reject`` or ``continue``. ``continue`` asks the
evaluator for another sample. When the planned samples run out, an undecided
gate rejects.

Every decision is a pure function of the configured parameters and of the
observations in sample-index order. Gates use no random state, so the same
seeds and the same per-sample results always give the same decision, sample
count and statistics.

Configured numbers (thresholds, rates, ``alpha`` and ``beta``) are converted
to exact fractions from their shortest decimal ``repr``, so a configured
``0.05`` is exactly 1/20. Decisions are exact rational comparisons:

* ``threshold``: mean >= ``min``.
* ``one_sided_lcb``: normal-approximation bounds. The gate promotes when
  ``mean - z(1-alpha) * se >= min`` and rejects when
  ``mean + z(1-beta) * se <= min``. Squared exact forms avoid square roots.
* ``wilson_binomial``: one-sided Wilson score bounds on the success rate,
  compared with ``min_success_rate`` through the equivalent score test.
* ``sprt``: Wald's sequential probability ratio test for a Bernoulli success
  rate, H0 ``p = p0`` against H1 ``p = p1``. It promotes at
  ``LR >= (1-beta)/alpha`` and rejects at ``LR <= beta/(1-alpha)``.

Only the normal quantiles ``z(1-alpha)`` and ``z(1-beta)`` are floats (from
``statistics.NormalDist``). They enter the comparison as their exact binary
value. A decision never depends on how floats round the bounds it reports.

Ties are decided, not continued: a value exactly at the promotion boundary
promotes, and one exactly at the rejection boundary rejects. Promotion is
checked first, so a zero-variance stage whose mean equals ``min`` promotes.

The bounds and p-values in each record describe the samples seen so far. A
one-sided LCB or Wilson bound that is checked after every sample is a
repeated test, and its error rate is not the nominal ``alpha``. Only the SPRT
boundaries are designed for sequential use, and stopping SPRT at the planned
sample count changes its error rates as well. The ``error_control`` field in
each record says which case applies.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from statistics import NormalDist
from typing import Mapping, Sequence

GATE_POLICIES: tuple[str, ...] = ("threshold", "one_sided_lcb", "wilson_binomial", "sprt")
NUMERIC_POLICIES = frozenset({"threshold", "one_sided_lcb"})
BERNOULLI_POLICIES = frozenset({"wilson_binomial", "sprt"})

PROMOTE = "promote"
REJECT = "reject"
CONTINUE = "continue"

GATE_RECORD_SCHEMA = "libreevolve.cascade_statistical_gate.v1"

_OVERFLOW_MIDPOINT = 2**1024 - 2**970

_COMMON_KEYS = frozenset({"metric", "min_samples", "early_stopping"})
_POLICY_KEYS: dict[str, frozenset[str]] = {
    "threshold": frozenset({"min"}),
    "one_sided_lcb": frozenset({"min", "alpha", "beta"}),
    "wilson_binomial": frozenset({"min_success_rate", "success_threshold", "alpha", "beta"}),
    "sprt": frozenset({"p0", "p1", "success_threshold", "alpha", "beta"}),
}
_DEFAULT_MIN_SAMPLES = {"threshold": 1, "one_sided_lcb": 2, "wilson_binomial": 1, "sprt": 1}


class GateConfigError(ValueError):
    """A statistical gate configuration is invalid."""


def exact_fraction(label: str, value: object) -> Fraction:
    """Return the exact decimal value of a finite configured number."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GateConfigError(f"{label} must be a number")
    if isinstance(value, int):
        return Fraction(value)
    if not math.isfinite(value):
        raise GateConfigError(f"{label} must be finite")
    return Fraction(repr(float(value)))


def _probability(label: str, value: object, *, upper: Fraction = Fraction(1)) -> Fraction:
    number = exact_fraction(label, value)
    if number <= 0 or number >= upper:
        raise GateConfigError(f"{label} must be > 0 and < {float(upper):g}")
    return number


def _to_float(value: Fraction | None) -> float | None:
    return None if value is None else float(value)


def _finite_float(value: Fraction) -> float | None:
    """Return a finite float diagnostic, or ``None`` when it is out of range."""

    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and (result != 0.0 or value == 0) else None


def _sqrt_fraction(value: Fraction) -> float | None:
    """Take a Fraction square root without first rounding its scale to float."""

    if value < 0:
        raise ValueError("square root requires a non-negative fraction")
    if value == 0:
        return 0.0

    numerator, denominator = value.numerator, value.denominator
    exponent = numerator.bit_length() - denominator.bit_length()
    if exponent >= 0:
        if numerator < denominator << exponent:
            exponent -= 1
    elif numerator << -exponent < denominator:
        exponent -= 1
    root_exponent = exponent // 2
    # Rounding the scaled square can hide overflow at the midpoint
    # between the largest finite binary64 value and 2**1024.
    if root_exponent > 1023 or (root_exponent == 1023 and value >= _OVERFLOW_MIDPOINT**2):
        return None
    if root_exponent < -1022:
        # Round once in units of 2**-1074. Compare squared values at
        # the midpoint so no float conversion can turn a near tie into a tie.
        scaled_numerator = numerator << (2 * 1074)
        units = math.isqrt(scaled_numerator // denominator)
        midpoint_squared = (2 * units + 1) ** 2 * denominator
        four_scaled = 4 * scaled_numerator
        if four_scaled > midpoint_squared or (four_scaled == midpoint_squared and units % 2):
            units += 1
        return math.ldexp(units, -1074) if units else None

    if root_exponent >= 0:
        scaled = value / (1 << (2 * root_exponent))
    else:
        scaled = value * (1 << (-2 * root_exponent))
    try:
        result = math.ldexp(math.sqrt(float(scaled)), root_exponent)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result != 0.0 else None


def _sqrt_fraction_for_bound(value: Fraction) -> Fraction:
    """Approximate a square root as a fraction without rounding its scale.

    Retain extra bits for the addition to the mean, including cancellation,
    before converting the final bound to a float.
    """
    if not value:
        return Fraction(0)
    numerator_root = math.isqrt(value.numerator)
    denominator_root = math.isqrt(value.denominator)
    if numerator_root**2 == value.numerator and denominator_root**2 == value.denominator:
        return Fraction(numerator_root, denominator_root)
    exponent = (value.numerator.bit_length() - value.denominator.bit_length()) // 2
    shift = 160 - exponent
    scaled = value * (1 << (2 * shift)) if shift >= 0 else value / (1 << (-2 * shift))
    root = math.isqrt(scaled.numerator // scaled.denominator)
    return Fraction(root, 1 << shift) if shift >= 0 else Fraction(root * (1 << -shift))


def _confidence_bound(mean: Fraction, se_squared: Fraction, z: float, *, upper: bool) -> float | None:
    """Compute a bound without losing a small difference to cancellation."""
    z_fraction = Fraction(z)
    # The mean is finite and the margin is nonnegative. Only the midpoint
    # in the direction of the margin can be crossed, including an exact tie.
    distance = _OVERFLOW_MIDPOINT - mean if upper else _OVERFLOW_MIDPOINT + mean
    margin_squared = z_fraction**2 * se_squared
    if margin_squared >= distance**2:
        return None

    margin = z_fraction * _sqrt_fraction_for_bound(se_squared)
    if (upper and mean < 0) or (not upper and mean > 0):
        # Rationalize the difference; the numerator must remain exact even
        # when the approximate square root is indistinguishable from the mean.
        magnitude = (mean * mean - margin_squared) / (abs(mean) + margin)
        bound = -magnitude if upper else magnitude
    else:
        bound = mean + margin if upper else mean - margin
    # A truncated denominator in the rationalized difference can push an
    # exactly finite result just over the midpoint.
    if abs(bound) >= _OVERFLOW_MIDPOINT:
        return sys.float_info.max if upper else -sys.float_info.max
    return _finite_float(bound)


@dataclass(frozen=True)
class GateSpec:
    """Validated parameters of one stage's statistical gate."""

    policy: str
    metric: str
    min_samples: int
    planned_samples: int
    early_stopping: bool = True
    threshold: Fraction | None = None
    success_threshold: Fraction | None = None
    p1: Fraction | None = None
    alpha: Fraction | None = None
    beta: Fraction | None = None

    @classmethod
    def from_config(
        cls,
        policy: object,
        params: object,
        *,
        planned_samples: object,
        label: str = "gate",
    ) -> "GateSpec":
        if policy not in GATE_POLICIES:
            raise GateConfigError(f"{label}.gate_policy must be one of {list(GATE_POLICIES)}")
        assert isinstance(policy, str)
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            raise GateConfigError(f"{label}.gate must be a mapping")
        unknown = sorted(str(key) for key in params if key not in _COMMON_KEYS | _POLICY_KEYS[policy])
        if unknown:
            raise GateConfigError(f"{label}.gate has unsupported fields for {policy} {unknown}")
        if isinstance(planned_samples, bool) or not isinstance(planned_samples, int) or planned_samples < 1:
            raise GateConfigError(f"{label}.samples must be an integer >= 1")

        default_metric = "is_valid" if policy in BERNOULLI_POLICIES else "fitness"
        metric = params.get("metric", default_metric)
        if not isinstance(metric, str) or not metric:
            raise GateConfigError(f"{label}.gate.metric must be a non-empty string")
        if policy in NUMERIC_POLICIES and metric == "is_valid":
            raise GateConfigError(f"{label}.gate.metric must be numeric for {policy}")

        min_samples = params.get("min_samples", _DEFAULT_MIN_SAMPLES[policy])
        floor = 2 if policy == "one_sided_lcb" else 1
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < floor:
            raise GateConfigError(f"{label}.gate.min_samples must be an integer >= {floor}")
        if min_samples > planned_samples:
            raise GateConfigError(f"{label}.samples must be >= gate.min_samples")

        early_stopping = params.get("early_stopping", True)
        if not isinstance(early_stopping, bool):
            raise GateConfigError(f"{label}.gate.early_stopping must be a boolean")
        if policy == "threshold" and early_stopping and "early_stopping" in params:
            raise GateConfigError(f"{label}.gate.early_stopping is not supported for threshold")
        if policy == "threshold":
            early_stopping = False

        kwargs: dict = {}
        if policy in NUMERIC_POLICIES:
            if "min" not in params:
                raise GateConfigError(f"{label}.gate.min is required for {policy}")
            kwargs["threshold"] = exact_fraction(f"{label}.gate.min", params["min"])
        if policy in BERNOULLI_POLICIES:
            if "success_threshold" in params:
                if metric == "is_valid":
                    raise GateConfigError(
                        f"{label}.gate.success_threshold is unsupported when metric is 'is_valid'"
                    )
                kwargs["success_threshold"] = exact_fraction(
                    f"{label}.gate.success_threshold", params["success_threshold"]
                )
            elif metric != "is_valid":
                raise GateConfigError(
                    f"{label}.gate.success_threshold is required unless metric is 'is_valid'"
                )
        if policy == "wilson_binomial":
            if "min_success_rate" not in params:
                raise GateConfigError(f"{label}.gate.min_success_rate is required")
            kwargs["threshold"] = _probability(
                f"{label}.gate.min_success_rate", params["min_success_rate"]
            )
        if policy == "sprt":
            for key in ("p0", "p1"):
                if key not in params:
                    raise GateConfigError(f"{label}.gate.{key} is required for sprt")
            kwargs["threshold"] = _probability(f"{label}.gate.p0", params["p0"])
            kwargs["p1"] = _probability(f"{label}.gate.p1", params["p1"])
            if kwargs["p1"] <= kwargs["threshold"]:
                raise GateConfigError(f"{label}.gate.p1 must be > p0")
        if policy != "threshold":
            for key in ("alpha", "beta"):
                if key not in params:
                    raise GateConfigError(f"{label}.gate.{key} is required for {policy}")
            # z(1-alpha) must be positive for one-sided bounds, so alpha < 1/2.
            upper = Fraction(1) if policy == "sprt" else Fraction(1, 2)
            kwargs["alpha"] = _probability(f"{label}.gate.alpha", params["alpha"], upper=upper)
            kwargs["beta"] = _probability(f"{label}.gate.beta", params["beta"], upper=upper)
            if policy == "sprt" and kwargs["alpha"] + kwargs["beta"] >= 1:
                raise GateConfigError(f"{label}.gate.alpha + beta must be < 1 for sprt")
        return cls(
            policy=policy,
            metric=metric,
            min_samples=min_samples,
            planned_samples=planned_samples,
            early_stopping=early_stopping,
            **kwargs,
        )

    @property
    def is_bernoulli(self) -> bool:
        return self.policy in BERNOULLI_POLICIES

    def to_record(self) -> dict:
        return {
            "policy": self.policy,
            "metric": self.metric,
            "min_samples": self.min_samples,
            "planned_samples": self.planned_samples,
            "early_stopping": self.early_stopping,
            "threshold": _to_float(self.threshold),
            "success_threshold": _to_float(self.success_threshold),
            "p1": _to_float(self.p1),
            "alpha": _to_float(self.alpha),
            "beta": _to_float(self.beta),
        }


@dataclass(frozen=True)
class GateDecision:
    """One evaluation of a gate over the first ``sample_count`` observations."""

    policy: str
    decision: str
    sample_count: int
    final: bool
    reason: str
    lower_bound: float | None = None
    upper_bound: float | None = None
    p_value: float | None = None
    statistic_name: str | None = None
    statistic: float | None = None
    critical_values: dict = field(default_factory=dict)
    summary: dict = field(default_factory=dict)

    @property
    def decisive(self) -> bool:
        return self.decision != CONTINUE

    def to_record(self) -> dict:
        return {
            "decision": self.decision,
            "sample_count": self.sample_count,
            "final": self.final,
            "reason": self.reason,
            "lower_bound": self.lower_bound,
            "upper_bound": self.upper_bound,
            "p_value": self.p_value,
            "statistic_name": self.statistic_name,
            "statistic": self.statistic,
            "critical_values": dict(self.critical_values),
            "summary": dict(self.summary),
        }


def normal_quantile(probability: Fraction) -> float:
    return NormalDist().inv_cdf(float(probability))


def binomial_upper_tail(successes: int, trials: int, probability: Fraction) -> Fraction:
    """Exact ``P(X >= successes)`` for ``X ~ Binomial(trials, probability)``."""

    if successes <= 0:
        return Fraction(1)
    if successes > trials:
        return Fraction(0)
    q = 1 - probability
    return sum(
        (Fraction(math.comb(trials, k)) * probability**k * q ** (trials - k) for k in range(successes, trials + 1)),
        Fraction(0),
    )


def wilson_bound(successes: int, trials: int, z: float, *, upper: bool) -> float:
    """One-sided Wilson score bound for a success rate, clamped to [0, 1]."""

    if trials <= 0:
        return 1.0 if upper else 0.0
    phat = successes / trials
    z2 = z * z
    denominator = 1.0 + z2 / trials
    center = (phat + z2 / (2.0 * trials)) / denominator
    margin = z * math.sqrt(phat * (1.0 - phat) / trials + z2 / (4.0 * trials * trials)) / denominator
    return min(1.0, center + margin) if upper else max(0.0, center - margin)


def observation_fraction(value: float | int) -> Fraction:
    return Fraction(value) if isinstance(value, int) else Fraction(repr(float(value)))


def evaluate_gate(spec: GateSpec, observations: Sequence[object], *, final: bool) -> GateDecision:
    """Evaluate ``spec`` over ``observations`` (numbers, or booleans for Bernoulli gates)."""

    n = len(observations)
    if spec.policy == "threshold":
        return _threshold_gate(spec, observations, final=final)
    if spec.policy == "one_sided_lcb":
        return _lcb_gate(spec, observations, final=final)
    successes = sum(1 for item in observations if item is True)
    if spec.policy == "wilson_binomial":
        return _wilson_gate(spec, successes, n, final=final)
    return _sprt_gate(spec, successes, n, final=final)


def _undecided(spec: GateSpec, decision: GateDecision, *, final: bool, reason: str) -> GateDecision:
    if decision.decisive:
        return decision
    if decision.sample_count < spec.min_samples:
        reason = "insufficient_samples"
    elif not final:
        reason = "continue_sampling"
    return GateDecision(
        policy=decision.policy,
        decision=REJECT if final else CONTINUE,
        sample_count=decision.sample_count,
        final=final,
        reason=reason,
        lower_bound=decision.lower_bound,
        upper_bound=decision.upper_bound,
        p_value=decision.p_value,
        statistic_name=decision.statistic_name,
        statistic=decision.statistic,
        critical_values=decision.critical_values,
        summary=decision.summary,
    )


def _numeric_values(observations: Sequence[object]) -> list[Fraction]:
    values: list[Fraction] = []
    for item in observations:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise ValueError("numeric gate observations must be finite numbers")
        values.append(observation_fraction(item))
    return values


def _threshold_gate(spec: GateSpec, observations: Sequence[object], *, final: bool) -> GateDecision:
    values = _numeric_values(observations)
    n = len(values)
    assert spec.threshold is not None
    mean = sum(values, Fraction(0)) / n if n else None
    decision = CONTINUE
    reason = "continue_sampling"
    if final and n >= spec.min_samples and mean is not None:
        decision = PROMOTE if mean >= spec.threshold else REJECT
        reason = "mean_at_or_above_threshold" if decision == PROMOTE else "mean_below_threshold"
    result = GateDecision(
        policy=spec.policy,
        decision=decision,
        sample_count=n,
        final=final,
        reason=reason,
        statistic_name="mean",
        statistic=_to_float(mean),
        critical_values={"min": float(spec.threshold)},
        summary={"mean": _to_float(mean)},
    )
    return _undecided(spec, result, final=final, reason="mean_below_threshold")


def _lcb_gate(spec: GateSpec, observations: Sequence[object], *, final: bool) -> GateDecision:
    values = _numeric_values(observations)
    n = len(values)
    assert spec.threshold is not None and spec.alpha is not None and spec.beta is not None
    z_alpha = normal_quantile(1 - spec.alpha)
    z_beta = normal_quantile(1 - spec.beta)
    critical = {"min": float(spec.threshold), "z_alpha": z_alpha, "z_beta": z_beta}
    if n < 2:
        result = GateDecision(
            policy=spec.policy,
            decision=CONTINUE,
            sample_count=n,
            final=final,
            reason="continue_sampling",
            statistic_name="z_score",
            critical_values=critical,
            summary={"mean": _to_float(values[0]) if values else None},
        )
        return _undecided(spec, result, final=final, reason="insufficient_samples")
    mean = sum(values, Fraction(0)) / n
    variance = sum(((value - mean) ** 2 for value in values), Fraction(0)) / (n - 1)
    gap = mean - spec.threshold
    # se**2 = variance / n; compare gap**2 with z**2 * se**2 scaled by n.
    gap_sq_n = gap * gap * n
    promote = gap >= 0 and gap_sq_n >= Fraction(z_alpha) ** 2 * variance
    reject = gap <= 0 and gap_sq_n >= Fraction(z_beta) ** 2 * variance
    se_fraction = _sqrt_fraction(variance / n)
    mean_f = float(mean)
    if variance == 0:
        z_score = None
        p_value = 0.0 if gap >= 0 else 1.0
    else:
        z_squared = gap * gap / (variance / n)
        z_score = _sqrt_fraction(z_squared)
        if gap < 0 and z_score is not None:
            z_score = -z_score
        p_value = (
            (0.5 if z_squared < 1 else (0.0 if gap > 0 else 1.0))
            if z_score is None
            else 1.0 - NormalDist().cdf(z_score)
        )
    decision = CONTINUE
    reason = "continue_sampling"
    if n >= spec.min_samples and (spec.early_stopping or final):
        if promote:
            decision, reason = PROMOTE, "lower_confidence_bound_at_or_above_min"
        elif reject:
            decision, reason = REJECT, "upper_confidence_bound_at_or_below_min"
    result = GateDecision(
        policy=spec.policy,
        decision=decision,
        sample_count=n,
        final=final,
        reason=reason,
        lower_bound=_confidence_bound(mean, variance / n, z_alpha, upper=False),
        upper_bound=_confidence_bound(mean, variance / n, z_beta, upper=True),
        p_value=p_value,
        statistic_name="z_score",
        statistic=z_score,
        critical_values=critical,
        summary={
            "mean": mean_f,
            "sample_variance": _finite_float(variance),
            "standard_error": se_fraction,
        },
    )
    return _undecided(spec, result, final=final, reason="lower_confidence_bound_below_min")


def _wilson_gate(spec: GateSpec, successes: int, n: int, *, final: bool) -> GateDecision:
    assert spec.threshold is not None and spec.alpha is not None and spec.beta is not None
    p0 = spec.threshold
    z_alpha = normal_quantile(1 - spec.alpha)
    z_beta = normal_quantile(1 - spec.beta)
    excess = successes - n * p0
    scale = n * p0 * (1 - p0)
    # Wilson lower >= p0  <=>  k >= n*p0 and (k - n*p0)**2 >= z**2 * n*p0*(1-p0).
    promote = n > 0 and excess >= 0 and excess * excess >= Fraction(z_alpha) ** 2 * scale
    reject = n > 0 and excess <= 0 and excess * excess >= Fraction(z_beta) ** 2 * scale
    decision = CONTINUE
    reason = "continue_sampling"
    if n >= spec.min_samples and (spec.early_stopping or final):
        if promote:
            decision, reason = PROMOTE, "wilson_lower_bound_at_or_above_min_success_rate"
        elif reject:
            decision, reason = REJECT, "wilson_upper_bound_at_or_below_min_success_rate"
    result = GateDecision(
        policy=spec.policy,
        decision=decision,
        sample_count=n,
        final=final,
        reason=reason,
        lower_bound=wilson_bound(successes, n, z_alpha, upper=False),
        upper_bound=wilson_bound(successes, n, z_beta, upper=True),
        p_value=float(binomial_upper_tail(successes, n, p0)) if n else None,
        statistic_name="success_rate",
        statistic=successes / n if n else None,
        critical_values={"min_success_rate": float(p0), "z_alpha": z_alpha, "z_beta": z_beta},
        summary={"successes": successes, "failures": n - successes},
    )
    return _undecided(spec, result, final=final, reason="wilson_lower_bound_below_min_success_rate")


def _sprt_gate(spec: GateSpec, successes: int, n: int, *, final: bool) -> GateDecision:
    assert spec.threshold is not None and spec.p1 is not None
    assert spec.alpha is not None and spec.beta is not None
    p0, p1, alpha, beta = spec.threshold, spec.p1, spec.alpha, spec.beta
    failures = n - successes
    ratio = (p1 / p0) ** successes * ((1 - p1) / (1 - p0)) ** failures
    accept_h1 = (1 - beta) / alpha
    accept_h0 = beta / (1 - alpha)
    log_lr = successes * math.log(p1 / p0) + failures * math.log((1 - p1) / (1 - p0))
    decision = CONTINUE
    reason = "continue_sampling"
    if n >= spec.min_samples and (spec.early_stopping or final):
        if ratio >= accept_h1:
            decision, reason = PROMOTE, "sprt_accepted_h1"
        elif ratio <= accept_h0:
            decision, reason = REJECT, "sprt_accepted_h0"
    z_alpha = normal_quantile(1 - alpha) if alpha < Fraction(1, 2) else 0.0
    z_beta = normal_quantile(1 - beta) if beta < Fraction(1, 2) else 0.0
    result = GateDecision(
        policy=spec.policy,
        decision=decision,
        sample_count=n,
        final=final,
        reason=reason,
        lower_bound=wilson_bound(successes, n, z_alpha, upper=False),
        upper_bound=wilson_bound(successes, n, z_beta, upper=True),
        p_value=float(binomial_upper_tail(successes, n, p0)) if n else None,
        statistic_name="log_likelihood_ratio",
        statistic=log_lr,
        critical_values={
            "p0": float(p0),
            "p1": float(p1),
            "log_accept_h1": math.log(accept_h1),
            "log_accept_h0": math.log(accept_h0),
        },
        summary={"successes": successes, "failures": failures},
    )
    return _undecided(spec, result, final=final, reason="sprt_truncated_undecided")


_ERROR_CONTROL = {
    "threshold": "deterministic_threshold_no_error_control",
    "one_sided_lcb": "normal_approximation_repeated_lcb_nominal_alpha_beta",
    "wilson_binomial": "wilson_score_repeated_bound_nominal_alpha_beta",
    "sprt": "wald_sprt_alpha_beta_truncated_at_planned_samples",
}


def sequential_gate(spec: GateSpec, observations: Sequence[object]) -> tuple[GateDecision, list[GateDecision]]:
    """Run ``spec`` over growing prefixes of ``observations`` in sample order.

    Returns the first decisive decision and the trace of evaluated prefixes.
    The last prefix counts as final only when it reaches ``planned_samples``.
    A shorter run whose gate is still undecided returns ``continue``.
    """

    trace: list[GateDecision] = []
    for count in range(1, len(observations) + 1):
        final = count >= spec.planned_samples
        decision = evaluate_gate(spec, observations[:count], final=final)
        trace.append(decision)
        if decision.decisive:
            return decision, trace
    if not trace:
        decision = evaluate_gate(spec, [], final=True)
        trace.append(decision)
    return trace[-1], trace


def gate_record(
    spec: GateSpec,
    decision: GateDecision,
    trace: Sequence[GateDecision],
    *,
    executed_samples: int,
    seeds: Sequence[object] = (),
    pruning_reason: str | None = None,
) -> dict:
    """Return the JSON-safe stage record for a gate decision."""

    if pruning_reason is None and decision.decision == REJECT:
        pruning_reason = decision.reason
    return {
        "schema": GATE_RECORD_SCHEMA,
        "gate_policy": spec.policy,
        "spec": spec.to_record(),
        "error_control": _ERROR_CONTROL[spec.policy],
        "decision": decision.decision,
        "passed": decision.decision == PROMOTE,
        "sample_count": decision.sample_count,
        "executed_samples": executed_samples,
        "planned_samples": spec.planned_samples,
        "stopped_early": decision.decisive and decision.sample_count < spec.planned_samples,
        "lower_bound": decision.lower_bound,
        "upper_bound": decision.upper_bound,
        "p_value": decision.p_value,
        "statistic_name": decision.statistic_name,
        "statistic": decision.statistic,
        "critical_values": dict(decision.critical_values),
        "reason": decision.reason,
        "pruning_reason": pruning_reason,
        "seeds": list(seeds[: decision.sample_count]),
        "trace": [step.to_record() for step in trace],
    }
