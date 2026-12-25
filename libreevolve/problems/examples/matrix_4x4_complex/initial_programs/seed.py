def solve(n: int = 4) -> dict:
    """Valid baseline: the standard 64-multiplication algorithm for 4x4 matrices.

    Entries are row-major (x11, x12, ..., x44). Each term [u, v, w] multiplies
    one entry of A by one entry of B and adds the product to one entry of C,
    so there is one term per (row, inner, col) triple: 4 * 4 * 4 = 64 terms.
    Coefficients may also be exact complex values written as [re, im] pairs.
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
    return {"multiplications": len(terms), "terms": terms}
