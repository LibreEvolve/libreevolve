# EVOLVE-BLOCK-START solve
def solve(case: dict[str, int]) -> dict[str, int | list[int] | list[list[int]]]:
    """Petersen graph and a bipartite circulant with a partial witness."""
    if case["degree"] == 3:
        outer = [[(i - 1) % 5, (i + 1) % 5, i + 5] for i in range(5)]
        inner = [[5 + (i - 2) % 5, 5 + (i + 2) % 5, i] for i in range(5)]
        return {"adjacency": outer + inner, "least_eigenvalue": -2}

    half = case["vertices"] // 2
    left = [[half + (i + j) % half for j in range(4)] for i in range(half)]
    right = [[(i - j) % half for j in range(4)] for i in range(half)]
    return {
        "adjacency": left + right,
        "least_eigenvalue": -4,
        "witness": list(range(0, half, 2)),
    }
# EVOLVE-BLOCK-END
