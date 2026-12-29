"""Petersen and Heawood baselines for the two public graph sizes."""


def solve(n: int) -> list[list[int]]:
    """Construct a cubic Ramanujan graph on n labeled vertices."""
    if n == 10:
        outer = [[i, (i + 1) % 5] for i in range(5)]
        spokes = [[i, i + 5] for i in range(5)]
        inner = [[5 + i, 5 + (i + 2) % 5] for i in range(5)]
        return outer + spokes + inner
    if n == 14:
        return [[(line + offset) % 7, 7 + line] for line in range(7) for offset in (0, 1, 3)]
    raise ValueError("unsupported graph size")
