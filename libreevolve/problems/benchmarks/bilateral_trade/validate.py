"""Exact finite independent bilateral-trade scoring.

Distributions are ordered pairs of (value, probability), represented by
Fractions. Values may be negative; masses must be nonnegative and sum to one.
Inputs convertible by Fraction are interpreted exactly (including floats).
"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable


Distribution = tuple[tuple[Fraction, Fraction], ...]


def _fraction(value: object) -> Fraction:
    try:
        fraction = Fraction(value)
        return Fraction(int(fraction.numerator), int(fraction.denominator))
    except (TypeError, ValueError, OverflowError, ZeroDivisionError) as exc:
        raise ValueError("values and probabilities must be finite rational numbers") from exc


def distribution_from_cdf(support: Iterable, cdf: Iterable) -> Distribution:
    """Convert a CDF on a strictly increasing finite support into exact masses.

    The CDF immediately before the first support point is zero and its final
    value must be exactly one. Zero masses at support points are permitted.
    """
    points = tuple(_fraction(x) for x in support)
    cumulative = tuple(_fraction(x) for x in cdf)
    if not points or len(points) != len(cumulative):
        raise ValueError("support and CDF must have the same nonzero length")
    if any(a >= b for a, b in zip(points, points[1:])):
        raise ValueError("support must be strictly increasing")
    previous = Fraction(0)
    masses = []
    for value in cumulative:
        if not previous <= value <= 1:
            raise ValueError("CDF must be nondecreasing and between zero and one")
        masses.append(value - previous)
        previous = value
    if previous != 1:
        raise ValueError("CDF must end at one")
    return tuple(zip(points, masses))


def equal_revenue_buyer(horizon: int) -> Distribution:
    """Return P(B >= m) = 1/m on 1..horizon, with P(B=horizon)=1/horizon."""
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive integer")
    return tuple(
        (Fraction(m), Fraction(1, m) - (Fraction(1, m + 1) if m < horizon else 0))
        for m in range(1, horizon + 1)
    )


def _validate_distribution(distribution: Iterable) -> Distribution:
    try:
        pairs = tuple((_fraction(value), _fraction(mass)) for value, mass in distribution)
    except (TypeError, ValueError) as exc:
        raise ValueError("distribution must contain value, mass pairs") from exc
    if not pairs or any(mass < 0 for _, mass in pairs):
        raise ValueError("distribution must have nonnegative mass and nonempty support")
    if any(a[0] >= b[0] for a, b in zip(pairs, pairs[1:])):
        raise ValueError("support must be strictly increasing")
    if sum((mass for _, mass in pairs), Fraction(0)) != 1:
        raise ValueError("probability mass must sum to one")
    return pairs


@dataclass(frozen=True)
class TradeScore:
    first_best: Fraction
    seller_offering: Fraction
    buyer_offering: Fraction
    random_offerer: Fraction
    fb_over_ro: Fraction | None


SELLER_SUPPORT = (Fraction(0), Fraction(1), Fraction(2))
BUYER_HORIZON = 2


@dataclass(frozen=True)
class EvaluationResult:
    fb_over_ro: float
    first_best_gft: float
    random_offerer_gft: float
    is_valid: bool

    def to_dict(self) -> dict[str, float | bool]:
        return {
            "fb_over_ro": self.fb_over_ro,
            "first_best_gft": self.first_best_gft,
            "random_offerer_gft": self.random_offerer_gft,
            "is_valid": self.is_valid,
        }


def score(seller: Iterable, buyer: Iterable) -> TradeScore:
    """Enumerate optimal take-it-or-leave-it prices and expected gains.

    The buyer accepts p <= value and the seller accepts p >= cost. Each
    offerer maximizes its own expected profit; profit ties choose the lowest
    price. Candidate prices are the other side's support and the offerer's
    own value (the latter ensures a zero-profit option), restricted to prices
    no worse than that value. Values are independently drawn. The returned
    ratio is first-best / Random-Offerer, or None when both gains are zero.
    """
    seller = _validate_distribution(seller)
    buyer = _validate_distribution(buyer)
    zero = Fraction(0)
    first_best = sum((sp * bp * max(b - s, zero)
                      for s, sp in seller for b, bp in buyer), zero)
    seller_gains = zero
    for s, sp in seller:
        prices = sorted({s} | {b for b, _ in buyer if b >= s})
        price = max(prices, key=lambda p: (p - s) * sum(
            (bp for b, bp in buyer if b >= p), zero))
        seller_gains += sp * sum((bp * (b - s) for b, bp in buyer if b >= price), zero)
    buyer_gains = zero
    for b, bp in buyer:
        prices = sorted({b} | {s for s, _ in seller if s <= b})
        price = max(prices, key=lambda p: (b - p) * sum(
            (sp for s, sp in seller if s <= p), zero))
        buyer_gains += bp * sum((sp * (b - s) for s, sp in seller if s <= price), zero)
    random_offerer = (seller_gains + buyer_gains) / 2
    if random_offerer == 0:
        if first_best != 0:
            raise ArithmeticError("positive first-best gains with zero Random-Offerer gains")
        ratio = None
    else:
        ratio = first_best / random_offerer
    return TradeScore(first_best, seller_gains, buyer_gains, random_offerer, ratio)


def _invalid_result() -> dict[str, float | bool]:
    return EvaluationResult(0.0, 0.0, 0.0, False).to_dict()


def evaluate(code: str) -> dict[str, float | bool]:
    """Run a seller-CDF candidate and score it with the fixed trade oracle."""
    try:
        namespace: dict[str, object] = {}
        exec(compile(code, "<bilateral-trade-candidate>", "exec"), namespace)  # noqa: S102
        if set(namespace) != {"__builtins__", "seller_cdf"}:
            return _invalid_result()
        candidate = namespace["seller_cdf"]
        if not callable(candidate):
            return _invalid_result()
        cdf = candidate()
        if type(cdf) is not tuple:
            return _invalid_result()
        seller = distribution_from_cdf(SELLER_SUPPORT, cdf)
        buyer = equal_revenue_buyer(BUYER_HORIZON)
        result = score(seller, buyer)
        ratio = 0.0 if result.fb_over_ro is None else float(result.fb_over_ro)
        first_best = float(result.first_best)
        random_offerer = float(result.random_offerer)
        if not all(map(_is_finite_nonnegative, (ratio, first_best, random_offerer))):
            return _invalid_result()
        return EvaluationResult(ratio, first_best, random_offerer, True).to_dict()
    except Exception:
        return _invalid_result()


def _is_finite_nonnegative(value: float) -> bool:
    return value >= 0 and value not in (float("inf"), float("-inf")) and value == value
