# EVOLVE-BLOCK-START solve
def solve(case: dict[str, int]) -> list[int]:
    """Cycle through constant blocks of k-1 positions for k-1 periods."""
    colors, width = case["colors"], case["k"] - 1
    length = min(case["target"], colors * width * width)
    return [(i // width) % colors for i in range(length)]
# EVOLVE-BLOCK-END
