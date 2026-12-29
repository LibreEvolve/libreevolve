# EVOLVE-BLOCK-START solve
def solve(name: str) -> list[tuple[int, int]]:
    if name in ("K5,5", "K6,6"):
        # Split each part as evenly as possible across opposite rays.
        offsets = [-2, -1, 1, 2, 3] if name == "K5,5" else [-3, -2, -1, 1, 2, 3]
        return [(x, 0) for x in offsets] + [(0, y) for y in offsets]

    # Q3 is two nested squares. For Q4, shift a second copy slightly
    # off-axis so the edges joining the copies do not overlap.
    cube = [(x, y) for r in (2, 1) for y in (-r, r) for x in (-r, r)]
    if name == "Q3":
        return cube
    return cube + [(x + 7, y + 1) for x, y in cube]
# EVOLVE-BLOCK-END
