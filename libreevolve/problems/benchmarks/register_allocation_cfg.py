"""Standalone API for the phi-free synthetic SSA CFG adapter."""

from libreevolve.problems.examples.register_allocation._register_allocation_support.cfg import (
    MAX_BLOCKS,
    MAX_INSTRUCTIONS,
    MAX_LOOP_DEPTH,
    SSABlock,
    SSAInstruction,
    build_interference_graph,
)

__all__ = [
    "MAX_BLOCKS", "MAX_INSTRUCTIONS", "MAX_LOOP_DEPTH", "SSABlock", "SSAInstruction",
    "build_interference_graph",
]
