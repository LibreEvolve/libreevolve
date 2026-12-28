# EVOLVE-BLOCK-START choose_tiles
def choose_tiles(m: int, n: int, k: int) -> tuple[int, int, int]:
    """Choose bounded tile sizes for a matrix product."""
    return min(m, 8), min(n, 8), min(k, 8)
# EVOLVE-BLOCK-END
