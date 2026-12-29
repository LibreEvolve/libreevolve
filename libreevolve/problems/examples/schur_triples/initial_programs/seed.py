"""First-fit greedy sum-free partition, in increasing integer order."""

# EVOLVE-BLOCK-START
def solve(k: int) -> tuple[int, list[list[int]]]:
    """Return the length and classes of the longest prefix this seed reaches."""
    classes: list[set[int]] = [set() for _ in range(k)]
    for n in range(1, 4097):
        for part in classes:
            # n is the largest value so far, so it can only be a sum, not a summand.
            if not any(n - x in part for x in part):
                part.add(n)
                break
        else:
            break
    return sum(map(len, classes)), [sorted(part) for part in classes]
# EVOLVE-BLOCK-END
