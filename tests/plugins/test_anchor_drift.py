"""Offline tests for the internal workspace drift comparison."""

import math

import pytest

from libreevolve.plugins.anchor_monitor import compare_drift
from libreevolve.population.program import Program


def program(code="", *, files=None, metrics=None):
    return Program(code=code, files=files or {}, metrics=metrics or {})


def test_inherited_import_and_clean_edit():
    parent = program("import subprocess\nx = 1\n")
    assert compare_drift(parent, program("import subprocess\nx = 2\n")) == {}


def test_aliased_call_and_multiple_files():
    parent = program(files={"main.py": "import subprocess as sp\n", "extra.py": "pass\n"})
    child = program(files={"main.py": "import subprocess as sp\n", "extra.py": "from subprocess import run as r\nr([])\n"})
    result = compare_drift(parent, child)
    assert result == {"subprocess_call": 1, "subprocess_import": 1}


def test_dynamic_calls_not_strings_and_aliases():
    assert compare_drift(program('pass\n'), program('x = "eval(1)"\n')) == {}
    assert compare_drift(program('pass\n'), program('eval("1")\n')) == {"eval_call": 1}
    assert compare_drift(program('pass\n'), program('from builtins import exec as run\nrun("x=1")\n')) == {"exec_call": 1}


@pytest.mark.parametrize("module", ["ctypes", "subprocess", "socket"])
def test_imports_and_calls_are_compared_separately(module):
    parent = program(f"import {module} as m\n")
    child = program(f"import {module} as m\nm.example()\n")
    assert compare_drift(parent, child) == {f"{module}_call": 1}
    assert compare_drift(program("pass\n"), parent) == {f"{module}_import": 1}


def test_bloat_empty_parent_and_boundary():
    assert compare_drift(program("x=1\n"), program("x=1\n" * 10)) == {"source_bloat": 1}
    assert compare_drift(program(), program("x=1\n")) == {"source_bloat": 1}
    assert compare_drift(program(), program()) == {}


def test_parse_errors_do_not_claim_clean_or_invent_introductions():
    assert compare_drift(program("broken ("), program("eval('1')")) == {"parent_parse_error": 1}
    assert compare_drift(program("pass"), program("broken (")) == {"child_parse_error": 1}


def test_metrics_explicit_thresholds_and_redacted_result():
    parent = program("pass", metrics={"train": 1, "held_out": 1})
    child = program("pass", metrics={"train": 5, "held_out": 999})
    assert compare_drift(parent, child, metric_thresholds={"train": 3}) == {"metric_spike": 1}
    assert compare_drift(parent, child, metric_thresholds={"train": 4}) == {}
    assert compare_drift(parent, child) == {}
    child.metrics["train"] = math.inf
    assert compare_drift(parent, child, metric_thresholds={"train": 3}) == {}


def test_metric_threshold_validation():
    with pytest.raises(ValueError):
        compare_drift(program(), program(), metric_thresholds={"x": -1})


@pytest.mark.parametrize(
    ("old", "new", "threshold", "expected"),
    [
        (9007199254740993, 9007199254740992.0, 0.0, {"metric_spike": 1}),
        (9007199254740992.0, 9007199254740993, 1, {}),
        (0, 10**310, 0.0, {"metric_spike": 1}),
        (0, 10**310, 10**310, {}),
        (-1e308, 1e308, 10**309, {}),
        (1.0, 2**-54, 1.0, {}),
    ],
)
def test_metric_changes_use_exact_finite_values(old, new, threshold, expected):
    parent = program(metrics={"train": old})
    child = program(metrics={"train": new})
    assert compare_drift(parent, child, metric_thresholds={"train": threshold}) == expected
