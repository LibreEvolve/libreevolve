"""Known eight-point starting construction for all three public cases."""

from typing import TypedDict


class PolygonCase(TypedDict):
    k: int
    empty_only: bool


# EVOLVE-BLOCK-START
def solve(case: PolygonCase) -> list[tuple[int, int]]:
    # This set avoids all convex pentagons, so also avoids empty pentagons
    # and convex hexagons. Larger hexagon-free sets can improve the score.
    return [
        (61, 89), (70, 65), (11, 0), (17, 81),
        (83, 40), (29, 23), (99, 11), (0, 99),
    ]
# EVOLVE-BLOCK-END
