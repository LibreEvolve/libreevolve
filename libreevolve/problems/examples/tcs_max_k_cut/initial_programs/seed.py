"""Unit-weight odd-path baselines for the two public auxiliary budgets."""


def solve(auxiliary: int) -> list[list[int]]:
    """Connect the two primary vertices by an odd path through all auxiliaries."""
    path = [0, *range(2, auxiliary + 2), 1]
    return [[u, v] for u, v in zip(path[:-1], path[1:], strict=True)]
