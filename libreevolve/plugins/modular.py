"""ImprovEvolve-inspired modular decomposition prompt guidance plugin.

The plugin adds a fixed prompt section asking the model to structure its
solution as ``generate_config`` / ``improve`` / ``perturb`` operations. It is
static guidance only: it neither enforces that interface on candidates nor
executes ImprovEvolve's search loop (arXiv 2602.10233), and it never adjusts
scores or makes model requests.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from libreevolve.plugins.base import PluginBase

if TYPE_CHECKING:
    from libreevolve.population.program import Program

DESCRIBED_OPERATIONS: tuple[str, ...] = ("generate_config", "improve", "perturb")

_GUIDANCE = (
    "[MODULAR DECOMPOSITION]\n"
    "Structure your solution as a class with three methods:\n"
    "  - generate_config(n: int) -> dict: generate an initial configuration\n"
    "  - improve(config: dict) -> dict:   improve an existing configuration\n"
    "  - perturb(config: dict) -> dict:   perturb to escape local optima\n"
    "(Inspired by ImprovEvolve arXiv:2602.10233; interface not enforced)\n"
)


class ModularPlugin(PluginBase):
    """Static modular-decomposition prompt guidance. Hook: ``build_extra_context``."""

    def __init__(self) -> None:
        self._contexts_built = 0

    def build_extra_context(self, parent: Program | None, inspirations: list[Program]) -> str:
        self._contexts_built += 1
        return _GUIDANCE

    def prompt_context_metadata(self) -> dict:
        return {
            "paper_inspiration": "ImprovEvolve",
            "strategy_policy": "static_prompt_only",
            "operation_selected": "static_modular_guidance",
            "operation_executed": False,
            "interface_enforced": False,
            "described_operations": list(DESCRIBED_OPERATIONS),
        }

    def run_artifacts_metadata(self) -> dict:
        return {
            "plugin": self.__class__.__name__,
            "contexts_built": self._contexts_built,
            "artifacts_written": False,
        }
