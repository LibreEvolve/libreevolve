from math import sqrt


# EVOLVE-BLOCK-START solve
def solve(minimum: int = 4) -> dict[str, object]:
    """Two unit rhombi sharing a vertex form the Moser spindle."""
    # Rotating by cos(theta) = 5/6 puts the far tips one unit apart.
    diamond = [[sqrt(3) / 2, 0.5], [sqrt(3), 0.0], [sqrt(3) / 2, -0.5]]
    c, s = 5 / 6, sqrt(11) / 6
    rotated = [[c * x - s * y, s * x + c * y] for x, y in diamond]
    return {
        "points": [[0, 0], *diamond, *rotated],
        "edges": [
            [0, 1], [1, 2], [2, 3], [3, 0], [1, 3],
            [0, 4], [4, 5], [5, 6], [6, 0], [4, 6], [2, 5],
        ],
        "requested_colors": 4,
    }
# EVOLVE-BLOCK-END
