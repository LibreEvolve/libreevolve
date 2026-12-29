def score(task, placement):
    """Prefer the feasible machine that leaves the least aggregate free space."""
    demand = task.demand
    remaining = tuple(free - need for free, need in zip(placement.free, demand))
    # Best fit packs compatible tasks while preserving larger machines for later.
    return -sum(remaining)
