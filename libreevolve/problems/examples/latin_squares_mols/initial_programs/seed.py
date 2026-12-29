# EVOLVE-BLOCK-START solve
def solve(n: int, k: int) -> list[list[list[int]]]:
    """Affine squares over GF(4), the prime fields, or the integers mod 10."""
    if n == 4:
        # Multiplication by 1, x and x+1 modulo x^2+x+1; addition is XOR.
        products = ((0, 1, 2, 3), (0, 2, 3, 1), (0, 3, 1, 2))
        return [[[i ^ value for value in row] for i in range(n)] for row in products[:k]]

    # Both slopes are units mod 10, but their difference is not: improve this pair.
    slopes = (1, 3) if n == 10 else range(1, k + 1)
    return [
        [[(i + slope * j) % n for j in range(n)] for i in range(n)]
        for slope in slopes
    ]
# EVOLVE-BLOCK-END
