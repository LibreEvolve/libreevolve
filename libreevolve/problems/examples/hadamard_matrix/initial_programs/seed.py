# EVOLVE-BLOCK-START solve
def solve(n: int) -> list[list[int]]:
    """Take the leading square of a Sylvester matrix of the next power of two."""
    return [[1 if (i & j).bit_count() % 2 == 0 else -1 for j in range(n)] for i in range(n)]
# EVOLVE-BLOCK-END
