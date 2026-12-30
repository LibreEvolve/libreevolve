"""Opt-in, in-memory observation of evaluated programs for graph search."""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

from libreevolve.plugins.base import PluginBase
from libreevolve.population.mcgs import Edge, MCGSGraph
from libreevolve.population.program import Program


class MCGSPlugin(PluginBase):
    """Pass an instance to ``evolve(plugins=[...])`` and inspect ``graph`` afterward.

    Observe valid evaluations with a hook score in the graph's [0, 1] domain,
    before archive admission. Never rescale scores or steer the search loop.
    """

    def __init__(self) -> None:
        self.graph = MCGSGraph()

    def on_run_start(self, run_dir: Path | None) -> None:
        self.graph = MCGSGraph()

    def _ensure_node(self, node: str) -> None:
        try:
            self.graph.stats(node)
        except KeyError:
            self.graph.add_node(node)

    def on_seed_evaluated(self, program: Program, score: float) -> None:
        self.on_evaluated(program, score)

    def on_evaluated(self, program: Program, score: float) -> float:
        if program.evaluation.get("is_valid") is not True or not 0 <= score <= 1:
            return score

        ancestors = program.lineage or ([program.parent_id] if program.parent_id else [])
        path = [*ancestors, program.id]
        for node in path:
            self._ensure_node(node)
        existing = set(self.graph.edges)
        for parent, child in pairwise(path):
            if Edge(parent, child, "expansion") not in existing:
                self.graph.add_expansion(parent, child)

        # Several prompts can be in flight. Use this candidate's visible IDs,
        # not the last prompt hook or the larger pool sampled before rendering.
        selection = program.metadata.get("inspiration_selection")
        diversity = selection.get("metric_diversity") if isinstance(selection, dict) else None
        visible = diversity.get("visible_program_ids") if isinstance(diversity, dict) else None
        if isinstance(visible, list):
            origin = "inspiration_selection.metric_diversity.visible_program_ids"
            for source in dict.fromkeys(item for item in visible if isinstance(item, str) and item):
                if source == program.id or Edge(source, program.id, "reference", origin) in existing:
                    continue
                self._ensure_node(source)
                self.graph.add_reference(source, program.id, origin=origin)

        self.graph.backpropagate(path, score)
        return score
