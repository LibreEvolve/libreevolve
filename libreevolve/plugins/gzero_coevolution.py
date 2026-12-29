"""Internal synthetic hint diagnostics inspired by G-Zero (arXiv:2605.09959).

The injected proposer returns a list of {"case": str, "hint": str} objects.
The generator receives (case, hint_or_none, probe) and returns a Boolean:
probe is "pass", "fail", or "case". Pass/fail are scripted controls with
known expected labels; case is the pseudo-label under measurement. Each is
sampled twice for both conditions. Each evaluation must yield both Boolean
outcomes across its valid case pairs. This filters uniform batches without
establishing ground truth. Callbacks must use synthetic public
material only; no candidate, evaluator evidence or held-out data is passed.
This component makes no model calls, trains nothing, and is not registered.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from libreevolve.plugins.base import PluginBase

if TYPE_CHECKING:
    from libreevolve.population.program import Program


class GZeroCoevolutionPlugin(PluginBase):
    """Measure matched hint effects without changing evaluator scores."""

    def __init__(
        self,
        proposer: Callable[[], object],
        generator: Callable[[str, str | None, str], object],
        *,
        max_cases: int = 20,
        max_chars: int = 2000,
    ) -> None:
        if not callable(proposer) or not callable(generator):
            raise ValueError("proposer and generator must be callable")
        for name, value in (("max_cases", max_cases), ("max_chars", max_chars)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self._proposer = proposer
        self._generator = generator
        self._max_cases = max_cases
        self._max_chars = max_chars
        self._reset()

    def _reset(self) -> None:
        self._proposed = 0
        self._paired = 0
        self._delta_sum = 0
        self._rejections: dict[str, int] = {}

    def on_run_start(self, run_dir: Path | None) -> None:
        self._reset()

    def _reject(self, reason: str, count: int = 1) -> None:
        self._rejections[reason] = self._rejections.get(reason, 0) + count

    def on_evaluated(self, program: Program, score: float) -> float:
        try:
            proposals = self._proposer()
        except Exception:
            self._reject("proposer_error")
            return score
        if type(proposals) is not list:
            self._reject("invalid_proposals")
            return score
        self._proposed += len(proposals)
        if len(proposals) > self._max_cases:
            self._reject("limit", len(proposals) - self._max_cases)
        batch_labels: set[bool] = set()
        batch_pairs = 0
        batch_delta = 0
        for item in proposals[:self._max_cases]:
            if (type(item) is not dict or set(item) != {"case", "hint"}
                    or not all(type(item[k]) is str and item[k].strip()
                               and len(item[k]) <= self._max_chars for k in ("case", "hint"))):
                self._reject("invalid_case")
                continue
            case, hint = item["case"], item["hint"]
            labels: list[bool] = []
            reason = None
            try:
                for condition in (None, hint):
                    for probe, expected in (("pass", True), ("fail", False), ("case", None)):
                        values = [self._generator(case, condition, probe) for _ in range(2)]
                        if any(type(value) is not bool for value in values):
                            reason = "invalid_label"
                            break
                        if values[0] != values[1]:
                            reason = "inconsistent"
                            break
                        if expected is not None and values[0] != expected:
                            reason = "failed_control"
                            break
                        if probe == "case":
                            labels.append(values[0])
                    if reason:
                        break
            except Exception:
                reason = "generator_error"
            if reason:
                self._reject(reason)
                continue
            batch_labels.update(labels)
            batch_pairs += 1
            batch_delta += int(labels[1]) - int(labels[0])

        # Gate the batch, not individual pairs: no change is a valid hint effect.
        if len(batch_labels) == 1:
            self._reject("trivial_batch", batch_pairs)
        else:
            self._paired += batch_pairs
            self._delta_sum += batch_delta
        return score

    def run_artifacts_metadata(self) -> dict:
        return {
            "plugin": type(self).__name__,
            "schema": "libreevolve.gzero_diagnostics.v1",
            "proposed_cases": self._proposed,
            "paired_cases": self._paired,
            "coverage": self._paired / self._proposed if self._proposed else 0.0,
            "hint_delta": self._delta_sum / self._paired if self._paired else None,
            "rejections": dict(self._rejections),
        }
