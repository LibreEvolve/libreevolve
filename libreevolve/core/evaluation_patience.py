"""Evaluation-count stagnation tracking, independent of the run loop.

Call ``observe`` exactly once for each completed training evaluation, not for
prompt attempts or skipped evaluations. Invalid and nonfinite results before
any valid finite score do not establish a baseline or consume patience.
Once latched, the tracker remains unchanged; a caller may pass the signal to
``StoppingController.record_external_stop(StopReason.STAGNATION_PATIENCE)``.
The stopping controller must have an enabled policy to record that signal.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import TypedDict

from libreevolve.core.stopping_policy import ScoreDirection


class EvaluationPatienceState(TypedDict):
    schema: str
    patience: int
    direction: str
    best_score: float | None
    count: int
    latched: bool


_SCHEMA = "libreevolve.evaluation_patience_state.v1"
_FIELDS = frozenset(EvaluationPatienceState.__annotations__)


def _finite_score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


class EvaluationPatience:
    """Count completed evaluations since the last strict score improvement."""

    def __init__(self, patience: int, direction: ScoreDirection | str) -> None:
        if isinstance(patience, bool) or not isinstance(patience, int) or patience <= 0:
            raise ValueError("patience must be a positive integer")
        try:
            self._direction = ScoreDirection(direction)
        except (ValueError, TypeError) as exc:
            raise ValueError("direction must be maximize or minimize") from exc
        self._patience = int(patience)
        self._best_score: float | None = None
        self._count = 0
        self._latched = False

    @property
    def best_score(self) -> float | None:
        return self._best_score

    @property
    def count(self) -> int:
        return self._count

    @property
    def latched(self) -> bool:
        return self._latched

    def observe(self, score: float | None, *, valid: bool = True) -> bool:
        """Record one completed evaluation and return the latched signal."""
        if not isinstance(valid, bool):
            raise ValueError("valid must be a bool")
        if self._latched:
            return True
        number = _finite_score(score) if valid else None
        if self._best_score is None:
            if number is not None:
                self._best_score = number
            return False
        if number is not None and (
            (self._direction is ScoreDirection.MAXIMIZE and number > self._best_score)
            or (self._direction is ScoreDirection.MINIMIZE and number < self._best_score)
        ):
            self._best_score = number
            self._count = 0
        else:
            self._count += 1
            self._latched = self._count == self._patience
        return self._latched

    def snapshot(self) -> EvaluationPatienceState:
        """Return a JSON-compatible snapshot, including its settings."""
        return {
            "schema": _SCHEMA,
            "patience": self._patience,
            "direction": self._direction.value,
            "best_score": self._best_score,
            "count": self._count,
            "latched": self._latched,
        }

    @classmethod
    def restore(
        cls, state: Mapping[str, object], patience: int, direction: ScoreDirection | str
    ) -> EvaluationPatience:
        """Restore only a complete, consistent snapshot with matching settings."""
        tracker = cls(patience, direction)
        if not isinstance(state, Mapping) or set(state) != _FIELDS or state["schema"] != _SCHEMA:
            raise ValueError("invalid evaluation patience state")
        saved_patience = state["patience"]
        if (
            type(saved_patience) is not int
            or saved_patience != tracker._patience
            or state["direction"] != tracker._direction.value
        ):
            raise ValueError("evaluation patience settings do not match")
        best = state["best_score"]
        number = _finite_score(best)
        count = state["count"]
        latched = state["latched"]
        if (
            (best is not None and number is None)
            or type(count) is not int
            or count < 0
            or count > tracker._patience
            or type(latched) is not bool
            or latched != (count == tracker._patience)
            or (best is None and count != 0)
        ):
            raise ValueError("inconsistent evaluation patience state")
        tracker._best_score = number
        tracker._count = count
        tracker._latched = latched
        return tracker
