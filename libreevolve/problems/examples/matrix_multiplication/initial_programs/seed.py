def solve(n: int = 2) -> list[list[list[int]]]:
    """Valid baseline: the naive rank-8 decomposition of 2x2 matrix multiplication.

    Entries are row-major (x11, x12, x21, x22). Each term [u, v, w] multiplies
    one entry of A by one entry of B and adds the product to one entry of C,
    so there is one term per (row, inner, col) triple: 2 * 2 * 2 = 8 terms.
    """

    def unit(index: int) -> list[int]:
        vector = [0] * (n * n)
        vector[index] = 1
        return vector

    terms = []
    for row in range(n):
        for col in range(n):
            for inner in range(n):
                terms.append(
                    [unit(row * n + inner), unit(inner * n + col), unit(row * n + col)]
                )
    return terms
