"""Offline checks for normalized maximization hypervolume."""
import itertools
import math
import random

import pytest

from libreevolve.population.pareto import pareto_hypervolume


def inclusion_exclusion(points, reference):
    total = 0.0
    for size in range(1, len(points) + 1):
        for subset in itertools.combinations(points, size):
            volume = math.prod(
                max(0.0, min(point[i] for point in subset) - base)
                for i, base in enumerate(reference)
            )
            total += (-1) ** (size + 1) * volume
    return total


def test_examples_and_invariance():
    order = ["x", "y"]
    assert pareto_hypervolume([], order) == 0
    assert pareto_hypervolume([{"x": .5, "y": .5}], order) == .25
    points = [{"x": .8, "y": .4}, {"x": .4, "y": .8}]
    assert pareto_hypervolume(points, order) == pytest.approx(.48)
    assert pareto_hypervolume(points + [points[0], {"x": .2, "y": .2}], order) == pytest.approx(.48)
    assert pareto_hypervolume(points, order, [.2, .1]) == pytest.approx(.26)
    assert pareto_hypervolume([{"x": .1, "y": .8}], order, [.2, .1]) == 0
    assert pareto_hypervolume([{"x": .7}, {"x": .3}], ["x"], [.2]) == pytest.approx(.5)


def test_three_dimensions():
    points = [{"x": .8, "y": .4, "z": .6}, {"x": .4, "y": .8, "z": .5}]
    assert pareto_hypervolume(points, ["x", "y", "z"]) == pytest.approx(.272)
    assert pareto_hypervolume(points, ["z", "x", "y"], [.1, .2, .3]) == pytest.approx(.062)


def test_generated_against_independent_inclusion_exclusion():
    rng = random.Random(817)
    for dimensions in range(1, 6):
        order = [str(i) for i in range(dimensions)]
        for _ in range(20):
            points = [tuple(rng.random() for _ in order) for _ in range(rng.randrange(7))]
            reference = [rng.random() * .4 for _ in order]
            vectors = [dict(zip(order, point)) for point in points]
            assert pareto_hypervolume(vectors, order, reference) == pytest.approx(
                inclusion_exclusion(points, reference), abs=1e-12
            )


@pytest.mark.parametrize("vectors,order,reference", [
    ([], [], None),
    ([], ["x", "x"], None),
    ([], ["x"], []),
    ([], ["x"], [float("nan")]),
    ([], ["x"], [1.1]),
    ([{}], ["x"], None),
    ([{"x": .5, "y": .5}], ["x"], None),
    ([{"x": float("inf")}], ["x"], None),
    ([{"x": -.1}], ["x"], None),
    ([{"x": True}], ["x"], None),
])
def test_invalid_inputs(vectors, order, reference):
    with pytest.raises(ValueError):
        pareto_hypervolume(vectors, order, reference)


def test_expensive_input_rejected():
    order = [str(i) for i in range(8)]
    vectors = [{name: .5 for name in order} for _ in range(20)]
    with pytest.raises(ValueError, match="large|expensive"):
        pareto_hypervolume(vectors, order)
