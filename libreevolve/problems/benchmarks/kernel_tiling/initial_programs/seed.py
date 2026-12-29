# EVOLVE-BLOCK-START choose_plan
def choose_plan(m: int, n: int, k: int) -> tuple[int, int, int, int, int, str]:
    """Choose bounded matrix tiles, output register blocks, and loop order."""
    tm = min(m, 8)
    tn = min(n, 8)
    tk = min(k, 8)
    rm = min(tm, 2)
    rn = min(tn, 2)
    return tm, tn, tk, rm, rn, "mkn"
# EVOLVE-BLOCK-END
