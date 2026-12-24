# EVOLVE-BLOCK-START network
def network(n: int = 9) -> list[tuple[int, int]]:
    """Valid baseline: bubble sort as a network of adjacent comparators."""
    comparators = []
    for end in range(n - 1, 0, -1):
        for i in range(end):
            comparators.append((i, i + 1))
    return comparators
# EVOLVE-BLOCK-END
