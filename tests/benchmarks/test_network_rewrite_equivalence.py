"""Exhaustive metamorphic checks of the two public sorting-network seeds."""

from importlib import import_module
from itertools import product
from pathlib import Path
import runpy

import pytest


EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples"


def apply_network(network, values):
    """Run comparators on a fresh list, independently of the bit-mask verifier."""
    wires = list(values)
    for a, b in network:
        low, high = sorted((a, b))
        if wires[low] > wires[high]:
            wires[low], wires[high] = wires[high], wires[low]
    return wires


def swap(network, index):
    result = list(network)
    result[index], result[index + 1] = result[index + 1], result[index]
    return result


def reflect(network, n):
    return [(n - 1 - b, n - 1 - a) for a, b in network]


def reverse_order(values):
    # Reflect wires and reverse the binary value order simultaneously.
    return [1 - value for value in reversed(values)]


def scores(validator, n, network):
    program = f"def network(n):\n    return {network!r}\n"
    cascade = validator.evaluate(program)
    reference = validator.reference_score("unused", [n], [network])
    return cascade, reference


@pytest.mark.parametrize("n,count,depth", [(8, 28, 13), (9, 36, 15)])
def test_disjoint_swaps_and_reflection_preserve_seed(n, count, depth):
    validator = import_module(f"libreevolve.problems.examples.sorting_network_{n}.validate")
    seed_path = EXAMPLES / f"sorting_network_{n}" / "initial_programs/seed.py"
    seed = runpy.run_path(str(seed_path))["network"](n)
    indices = [i for i in range(len(seed) - 1) if set(seed[i]).isdisjoint(seed[i + 1])]
    assert len(indices) >= 3
    swapped = [swap(seed, i) for i in indices[:3]]
    variants = [seed, *swapped, reflect(seed, n), *(reflect(net, n) for net in swapped)]
    assert all(net != seed for net in variants[1:])

    for bits in product((0, 1), repeat=n):
        original = apply_network(seed, bits)
        assert original == sorted(bits)
        for net in swapped:
            assert apply_network(net, bits) == original
        for net, reflected in zip([seed, *swapped], variants[4:]):
            assert apply_network(reflected, reverse_order(bits)) == reverse_order(apply_network(net, bits))
            assert apply_network(reflected, bits) == sorted(bits)

    base_cascade, base_reference = scores(validator, n, seed)
    assert base_cascade["is_valid"] is True
    assert base_cascade["comparator_count"] == count
    assert base_cascade["depth"] == depth
    assert base_cascade["network_score"] > 0
    assert base_reference == {
        "is_valid": True,
        "score": base_cascade["network_score"],
        "reason": None,
        "comparator_count": count,
        "depth": depth,
    }
    for net in variants:
        cascade, reference = scores(validator, n, net)
        for key in ("is_valid", "comparator_count", "depth", "network_score"):
            assert cascade[key] == base_cascade[key]
        assert reference == base_reference
        assert cascade["outputs"]["binary_inputs_checked"] == 2**n
        assert cascade["outputs"]["sorted_input_count"] == 2**n


@pytest.mark.parametrize("n", [8, 9])
def test_overlapping_swap_is_not_equivalent(n):
    validator = import_module(f"libreevolve.problems.examples.sorting_network_{n}.validate")
    seed_path = EXAMPLES / f"sorting_network_{n}" / "initial_programs/seed.py"
    seed = runpy.run_path(str(seed_path))["network"](n)
    assert seed[:2] == [(0, 1), (1, 2)]
    broken = swap(seed, 0)
    witness = [1] + [0] * (n - 1)
    assert apply_network(seed, witness) == sorted(witness)
    assert apply_network(broken, witness) == [0] * (n - 2) + [1, 0]
    cascade, reference = scores(validator, n, broken)
    assert cascade["is_valid"] is False
    assert cascade["network_score"] == 0.0
    assert cascade["outputs"]["reason"] == "unsorted"
    counterexample = cascade["outputs"]["counterexample"]
    assert apply_network(broken, counterexample) != sorted(counterexample)
    assert reference["is_valid"] is False
    assert reference["score"] == 0.0
    assert reference["reason"] == "unsorted"
    assert reference["comparator_count"] == cascade["comparator_count"] == len(seed)
    assert reference["depth"] == cascade["depth"]
