"""Deterministic capacity reservation for increasing-density arrivals."""


# EVOLVE-BLOCK-START
def decide_accept(
    weight: int, value: int, remaining_capacity: int, total_capacity: int, step_idx: int
) -> bool:
    if value >= 8 * weight:
        reserve = 0
    elif value >= 4 * weight:
        reserve = total_capacity // 4
    else:
        reserve = total_capacity // 2
    return remaining_capacity - weight >= reserve
# EVOLVE-BLOCK-END
