# EVOLVE-BLOCK-START solve
def solve(kind: str, size: int) -> list[int]:
    if kind == "labs":
        return [1 if i.bit_count() % 2 == 0 else -1 for i in range(size)]

    # Extend the ruler by the smallest mark that introduces only new distances.
    marks = [0]
    used: set[int] = set()
    while len(marks) < size:
        candidate = marks[-1] + 1
        while any(candidate - mark in used for mark in marks):
            candidate += 1
        used.update(candidate - mark for mark in marks)
        marks.append(candidate)
    return marks
# EVOLVE-BLOCK-END
