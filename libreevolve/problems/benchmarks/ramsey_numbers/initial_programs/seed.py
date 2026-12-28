# EVOLVE-BLOCK-START solve
def solve() -> list[list[int]]:
    """Return the five-cycle as a symmetric circulant coloring."""
    n = 5
    red_distances = {1, 4}
    return [
        [int(i != j and (i - j) % n in red_distances) for j in range(n)]
        for i in range(n)
    ]
# EVOLVE-BLOCK-END
