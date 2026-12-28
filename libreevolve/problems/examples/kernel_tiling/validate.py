"""Deterministic CPU correctness and modeled tile-efficiency evaluation."""

from __future__ import annotations

import numpy as np

# (rows, columns, reduction), including partial tiles and attention-like shapes.
SHAPES = ((16, 16, 16), (13, 21, 7), (24, 11, 19), (17, 23, 8), (12, 12, 32))


def blocked_product(a: np.ndarray, b: np.ndarray, tiles: tuple[int, int, int]) -> np.ndarray:
    """Multiply using clipped edge tiles and a separate accumulator."""
    m, k = a.shape
    n = b.shape[1]
    tm, tn, tk = tiles
    result = np.zeros((m, n), dtype=np.float64)
    for i in range(0, m, tm):
        for j in range(0, n, tn):
            for p in range(0, k, tk):
                result[i : i + tm, j : j + tn] += (
                    a[i : i + tm, p : p + tk] @ b[p : p + tk, j : j + tn]
                )
    return result


def tile_efficiency(m: int, n: int, k: int, tiles: tuple[int, int, int]) -> float:
    """Product of ideal/actual traffic and useful/padded arithmetic ratios."""
    tm, tn, tk = tiles
    cm, cn, ck = (m + tm - 1) // tm, (n + tn - 1) // tn, (k + tk - 1) // tk
    ideal = m * k + k * n + m * n
    traffic = cn * m * k + cm * k * n + m * n
    useful = m * n * k
    padded = cm * tm * cn * tn * ck * tk
    return (ideal / traffic) * (useful / padded)


def _invalid(reason: str) -> dict:
    return {"is_valid": False, "efficiency": 0.0, "outputs": {"reason": reason}}


def evaluate(code: str) -> dict:
    """Validate every choice and product before awarding the mean modeled score."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        choose = namespace.get("choose_tiles")
        if not callable(choose):
            return _invalid("missing_choose_tiles")
        choices = []
        for m, n, k in SHAPES:
            choice = choose(m, n, k)
            if (type(choice) not in (tuple, list) or len(choice) != 3
                    or any(type(x) is not int or not 1 <= x <= 64 for x in choice)):
                return _invalid("invalid_tiles")
            choices.append(tuple(choice))
    except BaseException as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")

    rng = np.random.default_rng(423)
    scores = []
    try:
        for (m, n, k), tiles in zip(SHAPES, choices, strict=True):
            a = rng.standard_normal((m, k))
            b = rng.standard_normal((k, n))
            expected = a @ b
            actual = blocked_product(a, b, tiles)
            if (actual.shape != (m, n) or not np.isfinite(expected).all()
                    or not np.isfinite(actual).all()
                    or not np.allclose(actual, expected, rtol=1e-10, atol=1e-10)):
                return _invalid("incorrect_product")
            scores.append(tile_efficiency(m, n, k, tiles))
    except Exception as error:
        return _invalid(f"evaluation_raised:{type(error).__name__}")
    return {"is_valid": True, "efficiency": sum(scores) / len(scores), "outputs": {"reason": None}}
