"""Identity ordering: a valid starting point that ignores graph structure."""


# EVOLVE-BLOCK-START order_vertices
def order_vertices(n: int, edges: list[tuple[int, int]]) -> list[int]:
    return list(range(n))
# EVOLVE-BLOCK-END
