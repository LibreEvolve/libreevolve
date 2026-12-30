"""Lifecycle hooks for optional LibreEvolve plugins."""

from __future__ import annotations

from abc import ABC
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from libreevolve.core.database import ProgramDatabase
    from libreevolve.population.program import Program


class PluginBase(ABC):
    """Base class for LibreEvolve plugins. Override only the hooks you need.

    Every hook has a no-op default, so a subclass that overrides nothing leaves
    a run unchanged. Hooks run in this order:

    ``on_run_start`` -> valid seed ``on_seed_evaluated`` hooks ->
    (``on_generation_start`` -> ``on_prompt_build`` ->
    ``on_candidate_evaluated`` -> ``on_generation_end``)* -> ``on_run_end``.

    ``on_prompt_build`` defaults to ``build_extra_context`` and
    ``on_candidate_evaluated`` defaults to ``on_evaluated``, so a plugin may
    override either name.
    """

    def on_run_start(self, run_dir: Path | None) -> None:
        """Called once before the first generation."""

    def on_generation_start(self, gen: int, db: ProgramDatabase | None) -> None:
        """Called before candidates of generation ``gen`` are sampled."""

    def on_seed_evaluated(self, program: Program, score: float) -> None:
        """Observe a valid seed before admission without changing its score."""

    def on_prompt_build(self, parent: Program | None, inspirations: list[Program]) -> str:
        """Return extra prompt context for ``parent``; empty adds nothing."""
        return self.build_extra_context(parent, inspirations)

    def build_extra_context(self, parent: Program | None, inspirations: list[Program]) -> str:
        return ""

    def on_candidate_evaluated(self, program: Program, score: float) -> float:
        """Return the (possibly adjusted) score of an evaluated candidate."""
        return self.on_evaluated(program, score)

    def on_evaluated(self, program: Program, score: float) -> float:
        return score

    def on_generation_end(self, gen: int, best: Program | None) -> None:
        """Called after generation ``gen`` is admitted to the database."""

    def on_run_end(self, best: Program | None) -> None:
        """Called once after the last generation, including on early stop."""

    def prompt_context_metadata(self) -> dict:
        """Manifest-safe metadata describing context the plugin added."""
        return {}

    def run_artifacts_metadata(self) -> dict:
        """Manifest-safe metadata describing artifacts the plugin wrote."""
        return {}
