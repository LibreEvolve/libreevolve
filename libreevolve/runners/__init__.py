"""Language-specific offline candidate runners.

Each runner builds and scores one candidate workspace on the local host and
returns a typed result that maps onto
:class:`~libreevolve.core.evaluator.EvaluationStageResult`.  These are local
subprocesses, not security sandboxes.  Wiring a runner into ``Config`` and
problem YAML is separate work; today a runner is used directly from Python or
from a problem-owned validator.
"""

from __future__ import annotations

from libreevolve.runners.rust import RustRunner
from libreevolve.runners.verilog import VerilogRunner

RUNNERS: dict[str, type] = {
    RustRunner.language: RustRunner,
    VerilogRunner.language: VerilogRunner,
}


def get_runner(language: str) -> type:
    """Return the runner class registered for ``language``."""
    try:
        return RUNNERS[language]
    except KeyError:
        raise KeyError(f"no runner registered for language {language!r}; known: {sorted(RUNNERS)}") from None


__all__ = ["RUNNERS", "get_runner"]
