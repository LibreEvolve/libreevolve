"""Public API for the synthetic three-tier simulator.

The implementation lives with the validator so a copied problem can run in
an offline evaluator subprocess without importing the source checkout.
"""

from libreevolve.problems.examples.storage_tier_placement.validate import (
    ObjectFeatures,
    Policy,
    SimulationResult,
    TierSpec,
    TraceEntry,
    simulate,
)

__all__ = ["ObjectFeatures", "Policy", "SimulationResult", "TierSpec", "TraceEntry", "simulate"]
