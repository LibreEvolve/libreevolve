# EVOLVE-BLOCK-START solve
def solve(m: int, n: int, s: int, t: int) -> list[list[int]]:
    """Greedily add edges in row-major order without closing a forbidden biclique."""
    from itertools import combinations

    row_masks = [0] * m
    for row in range(m):
        other_rows = [i for i in range(m) if i != row]
        for column in range(n):
            proposed = row_masks[row] | (1 << column)
            for group in combinations(other_rows, s - 1):
                common = proposed
                for i in group:
                    common &= row_masks[i]
                if common.bit_count() >= t:
                    break
            else:
                row_masks[row] = proposed
    return [[(mask >> column) & 1 for column in range(n)] for mask in row_masks]
# EVOLVE-BLOCK-END
