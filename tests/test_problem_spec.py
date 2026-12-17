from dataclasses import FrozenInstanceError

import pytest

from libreevolve.problems.problem_spec import ObjectiveSpec, ProblemSpec


def test_synthetic_contract_is_immutable():
    objective = ObjectiveSpec("loss", "minimize", (0.0, 1.0))
    spec = ProblemSpec("A fictional scalar task", (objective,), "loss")
    assert spec.objectives[0].direction == "minimize"
    with pytest.raises(FrozenInstanceError):
        spec.task = "changed"


@pytest.mark.parametrize("name,direction,bounds", [
    ("bad name", "minimize", (0, 1)),
    ("loss", "sideways", (0, 1)),
    ("loss", "minimize", (0, float("nan"))),
    ("loss", "minimize", (True, 1)),
    ("loss", "minimize", (0, 10**1000)),
    ("loss", "minimize", (1, 1)),
    ("loss", "minimize", [0, 1]),
])
def test_invalid_objective_is_rejected(name, direction, bounds):
    with pytest.raises(ValueError):
        ObjectiveSpec(name, direction, bounds)


def test_invalid_problem_is_rejected():
    objective = ObjectiveSpec("loss", "minimize", (0, 1))
    for task, objectives, primary in [
        (" ", (objective,), "loss"),
        ("task", (), "loss"),
        ("task", [objective], "loss"),
        ("task", (objective, objective), "loss"),
        ("task", (objective,), "missing"),
        ("task", ("loss",), "loss"),
    ]:
        with pytest.raises(ValueError):
            ProblemSpec(task, objectives, primary)
