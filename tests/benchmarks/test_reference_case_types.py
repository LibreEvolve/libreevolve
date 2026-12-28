"""Reference scorers require the exact JSON types of their fixed cases."""

import importlib
import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


NAMES = ("sorting", "sorting_network_8", "sorting_network_9", "circle_packing")
ROOT = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def fixture(name):
    validator = importlib.import_module(f"libreevolve.problems.examples.{name}.validate")
    seed = runpy.run_path(str(ROOT / name / "initial_programs" / "seed.py"))
    cases = validator.reference_cases("")
    function = seed[{"sorting": "sort_list", "circle_packing": "solve"}.get(name, "network")]
    outputs = [function(case) for case in cases]
    return validator, cases, json.loads(json.dumps(outputs))


@pytest.mark.parametrize("name", NAMES)
def test_json_round_trip_and_seed_metrics(name):
    validator, cases, outputs = fixture(name)
    cases = json.loads(json.dumps(cases))
    result = validator.reference_score("", cases, outputs)
    assert result["is_valid"] is True
    assert result["reason"] is None
    if name == "sorting":
        assert result["score"] == 1.0
    elif name == "circle_packing":
        assert result["score"] == pytest.approx(2.08)
    else:
        count, depth = (28, 13) if name.endswith("8") else (36, 15)
        assert result["comparator_count"] == count
        assert result["depth"] == depth
        assert result["score"] == validator.network_score(count, depth)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "alteration",
    ["outer_tuple", "outer_subclass", "missing", "extra", "different", "float", "int_subclass"],
)
def test_altered_cases_rejected(name, alteration):
    validator, cases, outputs = fixture(name)
    if alteration == "outer_tuple":
        cases = tuple(cases)
    elif alteration == "outer_subclass":
        cases = ListSubclass(cases)
    elif alteration == "missing":
        cases.pop()
    elif alteration == "extra":
        cases.append(cases[-1])
    elif name == "sorting":
        cases[1][0] = {"different": 8, "float": 7.0, "int_subclass": IntSubclass(7)}[alteration]
    else:
        value = cases[0]
        cases[0] = {
            "different": value + 1, "float": float(value), "int_subclass": IntSubclass(value)
        }[alteration]
    result = validator.reference_score("", cases, outputs)
    assert result["is_valid"] is False
    assert result["score"] == 0.0
    assert result["reason"] == "malformed_output"
    if name.startswith("sorting_network"):
        assert result["comparator_count"] == result["depth"] == 0


@pytest.mark.parametrize("alteration", ["inner_tuple", "inner_subclass", "false", "true"])
def test_sorting_inner_shapes_and_bools_rejected(alteration):
    validator, cases, outputs = fixture("sorting")
    if alteration == "inner_tuple":
        cases[1] = tuple(cases[1])
    elif alteration == "inner_subclass":
        cases[1] = ListSubclass(cases[1])
    elif alteration == "false":
        cases[4][1] = False
    else:
        cases[2][1] = True
    assert validator.reference_score("", cases, outputs) == {
        "is_valid": False, "score": 0.0, "reason": "malformed_output"
    }


@pytest.mark.parametrize("name", NAMES)
def test_normal_candidate_failure_metrics(name):
    validator, cases, outputs = fixture(name)
    if name == "sorting":
        outputs[1] = []
        expected = {"is_valid": True, "score": 12 / 13, "reason": None}
    elif name == "circle_packing":
        outputs[0] = []
        expected = {"is_valid": False, "score": 0.0, "reason": "wrong_count"}
    else:
        outputs[0] = []
        expected = {
            "is_valid": False, "score": 0.0, "reason": "unsorted",
            "comparator_count": 0, "depth": 0,
        }
    assert validator.reference_score("", cases, outputs) == expected


@pytest.mark.parametrize("name", NAMES)
def test_validator_runs_isolated(name):
    path = ROOT / name / "validate.py"
    script = "import runpy, sys; m = runpy.run_path(sys.argv[1]); assert m['reference_cases']('')"
    subprocess.run([sys.executable, "-I", "-B", "-c", script, str(path)], check=True)
