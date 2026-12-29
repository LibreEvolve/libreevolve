"""Exact Hoffman bounds for independently verified regular graphs.

The caller supplies a rational lower bound L for the least eigenvalue of the
adjacency matrix A. Exact symmetric elimination certifies A - L I is positive
semidefinite. A singular certificate also proves L is an eigenvalue, so L is
then the exact least eigenvalue; a nonsingular certificate is only a lower
bound. The Hoffman upper bound and its margin over the verified independence
fraction are exact fractions, including when that fraction is witness-based.
"""

from dataclasses import dataclass
from fractions import Fraction

from ..examples.regular_graph_indset.validate import certify_hoffman, check_graph
from .regular_graph_indset import GraphVerification


@dataclass(frozen=True)
class HoffmanScore:
    """Certificate and exact margin over the verified independence fraction."""

    verification: GraphVerification
    spectral_lower_bound: Fraction
    spectral_kind: str  # "exact" or "lower_bound"
    hoffman_bound: Fraction
    margin: Fraction


def score_hoffman_bound(
    adjacency: list[list[int]] | tuple[tuple[int, ...], ...],
    degree: int,
    spectral_lower_bound: Fraction | int | str,
    *,
    min_girth: int = 3,
    witness: list[int] | tuple[int, ...] | None = None,
) -> HoffmanScore:
    """Verify the graph and certify a rational spectral and Hoffman bound.

    The spectral input accepts an integer, Fraction, or Fraction-compatible
    string; floating-point inputs are rejected. Invalid claims raise ValueError.
    ``margin`` is the Hoffman upper bound minus the verified fraction; if the
    latter is witness-based, the margin is not the true gap to independence.
    """
    graph = check_graph(adjacency, degree, min_girth=min_girth, witness=witness)
    verification = GraphVerification(graph.girth, graph.fraction, graph.kind)
    if type(spectral_lower_bound) not in (int, str, Fraction):
        raise ValueError("spectral lower bound must be an exact rational")
    try:
        lower = Fraction(spectral_lower_bound)
        # Fraction copies can retain fixed-width integers that overflow during elimination.
        lower = Fraction(int(lower.numerator), int(lower.denominator))
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        raise ValueError("spectral lower bound must be an exact rational") from exc
    bound, singular = certify_hoffman(graph, lower)
    return HoffmanScore(verification, lower, "exact" if singular else "lower_bound",
                        bound, bound - verification.fraction)
