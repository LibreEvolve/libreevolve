"""Inert vocabulary for fictional task, reset, and model-role declarations.

These records assert identity only. They do not perform a reset, verify a
receipt, select a model, or evaluate a candidate.
"""
from dataclasses import dataclass
from enum import Enum


def _identifier(value: str, field: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{field} must be a nonempty trimmed string")


class ModelRole(str, Enum):
    RUN_MODEL = "run_model"
    AUTHORING_UTILITY = "authoring_utility"


@dataclass(frozen=True)
class TaskIdentity:
    task_id: str
    version: str

    def __post_init__(self):
        _identifier(self.task_id, "task_id")
        _identifier(self.version, "version")


@dataclass(frozen=True)
class ModelIdentity:
    role: ModelRole
    model_id: str
    version: str

    def __post_init__(self):
        if not isinstance(self.role, ModelRole):
            raise ValueError("role must be a ModelRole")
        _identifier(self.model_id, "model_id")
        _identifier(self.version, "version")


@dataclass(frozen=True)
class ResetReceipt:
    task: TaskIdentity
    receipt_id: str
    seed: int

    def __post_init__(self):
        if not isinstance(self.task, TaskIdentity):
            raise ValueError("task must be a TaskIdentity")
        _identifier(self.receipt_id, "receipt_id")
        if type(self.seed) is not int or self.seed < 0:
            raise ValueError("seed must be a nonnegative integer")
