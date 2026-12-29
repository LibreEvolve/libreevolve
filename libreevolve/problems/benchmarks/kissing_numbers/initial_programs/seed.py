def solve(dimension: int = 11) -> list[list[int]]:
    """Return the 2d cross-polytope vertices as an integral baseline."""
    return [
        [sign if i == axis else 0 for i in range(dimension)]
        for axis in range(dimension)
        for sign in (1, -1)
    ]
