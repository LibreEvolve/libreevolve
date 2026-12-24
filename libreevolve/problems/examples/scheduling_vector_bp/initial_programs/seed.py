def choose_machine(
    demand: tuple[int, int],
    free: list[tuple[int, int]],
    capacity: list[tuple[int, int]],
) -> int:
    """Valid first-fit baseline: the lowest-index machine with room for the task."""
    cpu, mem = demand
    for index, (free_cpu, free_mem) in enumerate(free):
        if cpu <= free_cpu and mem <= free_mem:
            return index
    return 0
