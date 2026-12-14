"""Compare caller-declared checkpoint experiment metadata, without executing it."""
from dataclasses import dataclass

from libreevolve.checkpoint_metadata import CheckpointMetadata


@dataclass(frozen=True)
class Declaration:
    checkpoint: CheckpointMetadata
    baseline: str
    seed: int
    budget: int
    budget_unit: str

    def __post_init__(self):
        if type(self.checkpoint) is not CheckpointMetadata:
            raise ValueError("checkpoint must be CheckpointMetadata")
        if self.baseline not in ("base", "dynamic-rl", "static-rl", "format-reward") or type(self.baseline) is not str:
            raise ValueError("unknown baseline")
        if type(self.seed) is not int or self.seed < 0:
            raise ValueError("seed must be a non-negative integer")
        if type(self.budget) is not int or self.budget <= 0:
            raise ValueError("budget must be a positive integer")
        if type(self.budget_unit) is not str or not self.budget_unit or self.budget_unit != self.budget_unit.strip() or len(self.budget_unit) > 256:
            raise ValueError("invalid budget unit")


def mismatches(left: Declaration, right: Declaration) -> tuple[str, ...]:
    """Return ordered mismatched controls; an empty tuple means declarations align."""
    if type(left) is not Declaration or type(right) is not Declaration:
        raise TypeError("expected Declaration values")
    controls = (
        ("task", left.checkpoint.task, right.checkpoint.task),
        ("evaluator", left.checkpoint.evaluator, right.checkpoint.evaluator),
        ("base", left.checkpoint.base, right.checkpoint.base),
        ("tokenizer", left.checkpoint.tokenizer, right.checkpoint.tokenizer),
        ("seed", left.seed, right.seed),
        ("budget", left.budget, right.budget),
        ("budget_unit", left.budget_unit, right.budget_unit),
    )
    return tuple(name for name, a, b in controls if a != b)
