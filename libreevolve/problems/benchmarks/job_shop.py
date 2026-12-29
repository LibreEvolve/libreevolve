"""Public API for the offline integer-tick job-shop simulator.

The implementation lives beside the validator so a scaffolded problem carries
its own simulator and includes it in evaluator companion provenance.
"""

from libreevolve.problems.examples.job_shop_scheduling.job_shop_simulator import (
    Evaluation,
    Instance,
    Priority,
    ScheduledOperation,
    ScheduleResult,
    evaluate,
    fifo,
    generate_instance,
    most_work_remaining,
    shortest_processing_time,
    simulate,
)

__all__ = [
    "Evaluation", "Instance", "Priority", "ScheduledOperation", "ScheduleResult",
    "evaluate", "fifo", "generate_instance", "most_work_remaining",
    "shortest_processing_time", "simulate",
]
