"""Separate reporting split: new random draws and previously unseen Zipf skews."""

from libreevolve.problems.examples.consistent_hashing_lb.validate import (
    Policy,
    TraceCase,
    Verdict,
    score_policy,
)


def held_out_cases() -> tuple[TraceCase, ...]:
    return (TraceCase(71, 0.75, 1), TraceCase(101, 1.25, 0))


def evaluate_holdout(assign_shard: Policy) -> Verdict:
    """Evaluate an explicitly supplied policy after search, never for fitness."""
    return score_policy(assign_shard, held_out_cases())
