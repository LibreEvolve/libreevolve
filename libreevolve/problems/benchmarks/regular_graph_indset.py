"""Offline checks for small regular graphs and independent-set witnesses.

Vertices are numbered 0 through n-1; each adjacency row is a list or tuple.
At most 64 vertices are accepted. Up to EXACT_SIZE_CUTOFF vertices, an exact
branch-and-bound search determines the independence number. Above that cutoff,
callers must supply a witness and the reported fraction is only a lower bound.
Malformed graphs and witnesses raise ValueError with deterministic diagnostics.
"""

from dataclasses import dataclass
from fractions import Fraction

from ..examples.regular_graph_indset.validate import (
    EXACT_SIZE_CUTOFF as EXACT_SIZE_CUTOFF,
    MAX_VERTICES as MAX_VERTICES,
    check_graph,
)


@dataclass(frozen=True)
class GraphVerification:
    """The graph's girth and an exact or witness-based independence fraction."""

    girth: int
    fraction: Fraction
    kind: str  # "exact" or "lower_bound"


def verify_regular_graph(
    adjacency: list[list[int]] | tuple[tuple[int, ...], ...],
    degree: int,
    *,
    min_girth: int = 3,
    witness: list[int] | tuple[int, ...] | None = None,
) -> GraphVerification:
    """Validate a simple d-regular graph and return its independence fraction.

    ``degree`` must be 3 or 4 and ``min_girth`` an integer of at least 3.
    A supplied witness is checked even when exact search is used. Diagnostics
    follow vertex and row order, and independent-set fractions are exact.
    """
    graph = check_graph(adjacency, degree, min_girth=min_girth, witness=witness)
    return GraphVerification(graph.girth, graph.fraction, graph.kind)
