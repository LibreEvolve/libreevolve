# EVOLVE-BLOCK-START solve
def solve(n: int) -> list[tuple[int, int]]:
    """Greedily fill the grid in order of shifted modular parabolas."""
    from itertools import combinations

    points: list[tuple[int, int]] = []
    for shift in range(n):
        for x in range(n):
            y = (x * x + shift) % n
            if any(
                (x - a) * (d - b) == (y - b) * (c - a)
                for (a, b), (c, d) in combinations(points, 2)
            ):
                continue
            points.append((x, y))
            if len(points) == 2 * n:
                return points
    return points
# EVOLVE-BLOCK-END
