"""Independent exact verifier for bounded equal-width step witnesses."""

from fractions import Fraction

MAX_BINS = 256
MAX_DENOMINATOR = 1_000_000


def maximum_overlap(heights):
    """Return exact (maximum, smallest maximizing shift) for h(x)*(1-h)(x+t).

    The complement is formed only on [0, 2]; both functions vanish elsewhere.
    Heights are pairs of integers, not floats. The correlation is linear between
    differences of bin boundaries, so its maximum occurs at one of those shifts.
    """
    if type(heights) not in (list, tuple) or not 1 <= len(heights) <= MAX_BINS:
        raise ValueError("expected between 1 and 256 height pairs")
    values = []
    for pair in heights:
        if type(pair) not in (list, tuple) or len(pair) != 2:
            raise ValueError("each height must be an integer numerator/denominator pair")
        numerator, denominator = pair
        if (type(numerator) is not int or type(denominator) is not int
                or not 1 <= denominator <= MAX_DENOMINATOR
                or not 0 <= numerator <= denominator):
            raise ValueError("height must be a bounded rational in [0, 1]")
        values.append(Fraction(numerator, denominator))
    n = len(values)
    width = Fraction(2, n)
    if sum(values, Fraction()) * width != 1:
        raise ValueError("the integral of h must be exactly one")
    complement = [1 - value for value in values]
    best = Fraction(-1)
    best_shift = Fraction(-2)
    for offset in range(-n, n + 1):
        overlap = width * sum(
            (values[i] * complement[i + offset]
             for i in range(max(0, -offset), min(n, n - offset))),
            Fraction(),
        )
        if overlap > best:
            best, best_shift = overlap, width * offset
    return best, best_shift


def evaluate(code: str) -> dict:
    """Evaluate candidate construct(); local execution is not a security sandbox."""
    try:
        namespace = {}
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        value, shift = maximum_overlap(namespace["construct"]())
        return {"is_valid": True, "overlap": float(value), "outputs": {"shift": float(shift)}}
    except BaseException:
        return {"is_valid": False, "overlap": 1.0, "outputs": {"shift": 0.0}}
