"""Inert, validated data contracts for describing a task and its objectives.

These objects do not load evaluators or execute tasks. Runtime configuration and
validation remain the responsibility of the existing problem loader.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Literal


@dataclass(frozen=True)
class ObjectiveSpec:
    """Describe a named metric, its direction, and its finite bounds."""

    name: str
    direction: Literal["maximize", "minimize"]
    bounds: tuple[float, float]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}", self.name
        ):
            raise ValueError("objective name must be a valid metric identifier")
        if self.direction not in ("maximize", "minimize"):
            raise ValueError("objective direction must be maximize or minimize")
        if not isinstance(self.bounds, tuple) or len(self.bounds) != 2:
            raise ValueError("objective bounds must be a pair")
        try:
            finite = all(
                not isinstance(x, bool)
                and isinstance(x, (int, float))
                and math.isfinite(x)
                for x in self.bounds
            )
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("objective bounds must be finite numbers")
        if self.bounds[0] >= self.bounds[1]:
            raise ValueError("objective bounds must be increasing")


@dataclass(frozen=True)
class ProblemSpec:
    """Describe a task and one or more uniquely named objectives."""

    task: str
    objectives: tuple[ObjectiveSpec, ...]
    primary_objective: str

    def __post_init__(self) -> None:
        if not isinstance(self.task, str) or not self.task.strip():
            raise ValueError("task must be non-empty text")
        if not isinstance(self.objectives, tuple) or not self.objectives:
            raise ValueError("objectives must be a non-empty tuple")
        if not all(isinstance(item, ObjectiveSpec) for item in self.objectives):
            raise ValueError("objectives must contain ObjectiveSpec values")
        names = [item.name for item in self.objectives]
        if len(set(names)) != len(names):
            raise ValueError("objective names must be unique")
        if not isinstance(self.primary_objective, str) or self.primary_objective not in names:
            raise ValueError("primary objective must name a declared objective")
