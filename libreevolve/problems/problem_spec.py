"""Typed, validated schema for a problem's task, evaluator, stages and objectives.

``load_problem`` builds a :class:`ProblemSpec` for every problem directory it
loads, so an invalid objective direction, non-finite bounds, a malformed stage
definition or a missing evaluator fails closed while the problem is loaded,
before any configuration is built or any model is called.

These objects are data only. They do not import, execute or sandbox an
evaluator; evaluation stays with the existing evaluator runtime.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
import math
import re
from typing import Literal

from libreevolve.core.redaction import redact_sensitive_text

ObjectiveDirection = Literal["maximize", "minimize"]
ObjectiveSource = Literal["evaluator", "final_fitness"]

OBJECTIVE_DIRECTIONS: frozenset[str] = frozenset({"maximize", "minimize"})
OBJECTIVE_SOURCES: frozenset[str] = frozenset({"evaluator", "final_fitness"})
RESERVED_OBJECTIVE_NAMES: frozenset[str] = frozenset({"is_valid"})
RESERVED_STAGE_NAMES: frozenset[str] = frozenset({"diff", "syntax", "validate"})

_OBJECTIVE_NAME_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}"
)
_STAGE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class StageMode(str, Enum):
    """How a configured evaluation stage obtains its metrics."""

    EXTERNAL_VALIDATOR = "external_validator"
    EMBEDDED_EVALUATE = "embedded_evaluate"


class EvaluatorKind(str, Enum):
    """Which evaluator entry point a problem provides."""

    VALIDATE_SCRIPT = "validate_script"
    EMBEDDED_ONLY = "embedded_only"


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class ObjectiveSpec:
    """A named metric with an optimization direction and finite bounds."""

    name: str
    direction: ObjectiveDirection
    bounds: tuple[float, float]
    source: ObjectiveSource = "evaluator"
    weight: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _OBJECTIVE_NAME_RE.fullmatch(self.name) is None:
            raise ValueError("objective name must be a valid metric identifier")
        if self.name in RESERVED_OBJECTIVE_NAMES:
            raise ValueError(f"objective name {self.name!r} is reserved")
        if self.direction not in OBJECTIVE_DIRECTIONS:
            raise ValueError(
                f"objective {self.name!r} direction must be 'maximize' or 'minimize'"
            )
        if not isinstance(self.bounds, tuple) or len(self.bounds) != 2:
            raise ValueError(f"objective {self.name!r} bounds must be a (lo, hi) pair")
        lo, hi = (_finite_number(bound) for bound in self.bounds)
        if lo is None or hi is None:
            raise ValueError(f"objective {self.name!r} bounds must be finite numbers")
        if lo >= hi:
            raise ValueError(f"objective {self.name!r} bounds must be strictly increasing")
        object.__setattr__(self, "bounds", (lo, hi))
        if self.source not in OBJECTIVE_SOURCES:
            raise ValueError(
                f"objective {self.name!r} source must be 'evaluator' or 'final_fitness'"
            )
        weight = _finite_number(self.weight)
        if weight is None or weight < 0.0:
            raise ValueError(
                f"objective {self.name!r} weight must be a finite non-negative number"
            )
        object.__setattr__(self, "weight", weight)

    @classmethod
    def from_mapping(cls, record: Mapping[str, object]) -> "ObjectiveSpec":
        """Build an objective from a normalized metrics.yaml record."""
        if not isinstance(record, Mapping):
            raise ValueError("objective record must be a mapping")
        raw_bounds = record.get("bounds", (0.0, 1.0))
        if not isinstance(raw_bounds, (list, tuple)):
            raise ValueError(f"objective {record.get('name')!r} bounds must be a (lo, hi) pair")
        return cls(
            name=record.get("name"),  # type: ignore[arg-type]
            direction=record.get("direction", "maximize"),  # type: ignore[arg-type]
            bounds=tuple(raw_bounds),  # type: ignore[arg-type]
            source=record.get("source", "evaluator"),  # type: ignore[arg-type]
            weight=record.get("weight", 1.0),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class StageSpec:
    """The schema-relevant part of one configured ``eval_stages`` entry."""

    index: int
    mode: StageMode = StageMode.EXTERNAL_VALIDATOR
    name: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.index, bool) or not isinstance(self.index, int) or self.index < 0:
            raise ValueError("stage index must be a non-negative integer")
        if not isinstance(self.mode, StageMode):
            raise ValueError(f"{self.label}.mode must be a StageMode")
        if self.name is not None:
            if (
                not isinstance(self.name, str)
                or _STAGE_NAME_RE.fullmatch(self.name) is None
                or redact_sensitive_text(self.name) != self.name
            ):
                raise ValueError(f"{self.label}.name must be a manifest-safe stage label")
            if self.name in RESERVED_STAGE_NAMES:
                raise ValueError(
                    f"{self.label}.name is reserved for a built-in eval stage: {self.name!r}"
                )

    @property
    def label(self) -> str:
        return f"eval_stages[{self.index}]"

    @property
    def needs_validate_script(self) -> bool:
        return self.mode is StageMode.EXTERNAL_VALIDATOR

    @classmethod
    def from_mapping(cls, index: int, record: object) -> "StageSpec":
        """Build a stage from one raw ``eval_stages`` mapping."""
        label = f"eval_stages[{index}]"
        if not isinstance(record, Mapping):
            raise ValueError(f"{label} must be a mapping")
        if not all(isinstance(key, str) for key in record):
            raise ValueError(f"{label} keys must be strings")
        raw_mode = record.get("mode", StageMode.EXTERNAL_VALIDATOR.value)
        allowed = sorted(mode.value for mode in StageMode)
        if not isinstance(raw_mode, str) or raw_mode not in allowed:
            raise ValueError(f"{label}.mode must be one of {allowed}, got {raw_mode!r}")
        mode = StageMode(raw_mode)
        if mode is StageMode.EMBEDDED_EVALUATE and "validate_path" in record:
            raise ValueError(
                f"{label}.validate_path is not supported for embedded_evaluate stages"
            )
        if mode is StageMode.EXTERNAL_VALIDATOR and "eval_inputs" in record:
            raise ValueError(f"{label}.eval_inputs requires mode='embedded_evaluate'")
        name = record.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError(f"{label}.name must be a manifest-safe stage label")
        return cls(index=index, mode=mode, name=name)


@dataclass(frozen=True)
class EvaluatorSpec:
    """Which evaluator entry point exists for the problem."""

    kind: EvaluatorKind
    validate_script: str | None = "validate.py"

    def __post_init__(self) -> None:
        if not isinstance(self.kind, EvaluatorKind):
            raise ValueError("evaluator kind must be an EvaluatorKind")
        if self.kind is EvaluatorKind.VALIDATE_SCRIPT:
            if not isinstance(self.validate_script, str) or not self.validate_script.strip():
                raise ValueError("a validate_script evaluator must name its script")
        elif self.validate_script is not None:
            raise ValueError("an embedded_only evaluator must not name a validate script")


@dataclass(frozen=True)
class ProblemSpec:
    """A task, its evaluator and stages, and uniquely named objectives."""

    task: str
    objectives: tuple[ObjectiveSpec, ...]
    primary_objective: str
    evaluator: EvaluatorSpec = EvaluatorSpec(EvaluatorKind.VALIDATE_SCRIPT)
    stages: tuple[StageSpec, ...] = ()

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
        if self.objective(self.primary_objective).source != "evaluator":
            raise ValueError("primary objective must use source 'evaluator'")
        if not isinstance(self.evaluator, EvaluatorSpec):
            raise ValueError("evaluator must be an EvaluatorSpec")
        if not isinstance(self.stages, tuple):
            raise ValueError("stages must be a tuple")
        if not all(isinstance(stage, StageSpec) for stage in self.stages):
            raise ValueError("stages must contain StageSpec values")
        if [stage.index for stage in self.stages] != list(range(len(self.stages))):
            raise ValueError("stage indexes must be contiguous from zero")
        stage_names = [stage.name for stage in self.stages if stage.name is not None]
        if len(set(stage_names)) != len(stage_names):
            raise ValueError("stage names must be unique")
        if self.evaluator.kind is EvaluatorKind.EMBEDDED_ONLY:
            if not self.stages:
                raise ValueError(
                    "an embedded_only evaluator requires at least one embedded_evaluate stage"
                )
            external = [stage.label for stage in self.stages if stage.needs_validate_script]
            if external:
                raise ValueError(
                    f"{external[0]} uses external_validator but the problem has no "
                    "validate.py evaluator"
                )

    @property
    def primary(self) -> ObjectiveSpec:
        return self.objective(self.primary_objective)

    def objective(self, name: str) -> ObjectiveSpec:
        for objective in self.objectives:
            if objective.name == name:
                return objective
        raise KeyError(f"Unknown objective {name!r}")

    @classmethod
    def from_records(
        cls,
        *,
        task: str,
        metrics: Sequence[Mapping[str, object]],
        primary_metric: str,
        validate_script_present: bool,
        eval_stages: Sequence[object] | None = None,
    ) -> "ProblemSpec":
        """Build a spec from loader records: metrics.yaml and raw eval_stages."""
        if isinstance(metrics, (str, bytes)) or not isinstance(metrics, Sequence):
            raise ValueError("metrics must be a sequence of mappings")
        objectives = tuple(ObjectiveSpec.from_mapping(record) for record in metrics)
        stages: tuple[StageSpec, ...] = ()
        if eval_stages is not None:
            if isinstance(eval_stages, (str, bytes)) or not isinstance(eval_stages, Sequence):
                raise ValueError("eval_stages must be a list of mappings")
            stages = tuple(
                StageSpec.from_mapping(index, record)
                for index, record in enumerate(eval_stages)
            )
        evaluator = (
            EvaluatorSpec(EvaluatorKind.VALIDATE_SCRIPT)
            if validate_script_present
            else EvaluatorSpec(EvaluatorKind.EMBEDDED_ONLY, None)
        )
        return cls(
            task=task,
            objectives=objectives,
            primary_objective=primary_metric,
            evaluator=evaluator,
            stages=stages,
        )
