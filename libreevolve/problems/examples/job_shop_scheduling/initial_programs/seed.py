def priority(
    op_duration: int,
    job_remaining_work: int,
    machine_load: int,
    op_index: int,
    due_time: int,
) -> float:
    """Shortest processing time first."""
    return -float(op_duration)
