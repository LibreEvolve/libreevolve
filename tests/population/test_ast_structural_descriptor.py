"""Offline, hand-counted checks for the fixed AST projection."""

import json
import math
import os
import subprocess
import sys

import pytest

from libreevolve.population.descriptors import ast_structural_descriptor


def test_empty_and_hand_counted_programs():
    assert ast_structural_descriptor("") == {
        "nesting": 0.0, "branches": 0.0, "loops": 0.0,
        "comprehensions": 0.0, "recursion": 0.0, "vocabulary": 0.0,
    }
    source = """\
def f(x):
    if x:
        for y in x:
            while y:
                f(y)
    return [z for z in x if z]
"""
    assert ast_structural_descriptor(source) == {
        "nesting": 3 / 8,
        "branches": 1 / 16,
        "loops": 2 / 16,
        "comprehensions": 1 / 8,
        "recursion": 1 / 8,
        # Identifiers f, x, y, z (argument x is already a name).
        "vocabulary": 4 / 64,
    }


def test_nested_scopes_and_direct_calls():
    source = """\
def outer():
    outer()
    def inner():
        outer()
        inner()
    def outer():
        outer()
    (lambda: outer())()
    class C:
        outer()
        def method(self):
            method()
            self.method()
"""
    assert ast_structural_descriptor(source)["recursion"] == 4 / 8


def test_comments_and_literals_do_not_become_code():
    assert ast_structural_descriptor('s = "if x: f()"\n# while y: f()\n') == (
        ast_structural_descriptor('s = "if x: f()"\n')
    )
    values = ast_structural_descriptor('s = "if x: f()"\n')
    assert values["branches"] == values["loops"] == values["recursion"] == 0
    assert values["vocabulary"] == 2 / 64


def test_operators_literals_and_arguments_are_distinct_vocabulary():
    # x, y, the literal 1, Add and Gt; repetitions do not add vocabulary.
    values = ast_structural_descriptor("def f(x, y):\n return x + y + 1 > 1\n")
    assert values["vocabulary"] == 6 / 64  # also function name f


def test_all_control_forms_and_saturation():
    source = """\
async def f(xs):
    async for x in xs:
        if x:
            pass
    while xs:
        pass
    return {x: x async for x in xs if x}, (x for x in xs)
"""
    result = ast_structural_descriptor(source)
    assert result["nesting"] == 2 / 8
    assert result["branches"] == 1 / 16
    assert result["loops"] == 2 / 16
    assert result["comprehensions"] == 2 / 8
    large = ast_structural_descriptor("\n".join(f"if x{i}: pass" for i in range(100)))
    assert large["branches"] == large["vocabulary"] == 1.0
    assert all(math.isfinite(v) and 0 <= v <= 1 for v in large.values())


def test_stability_across_other_inputs_and_hash_seeds():
    source = "def f(x):\n return f(x - 1) if x else 0\n"
    before = ast_structural_descriptor(source)
    ast_structural_descriptor("for a in b:\n print(a)\n")
    assert ast_structural_descriptor(source) == before
    script = ("import json; from libreevolve.population.descriptors import "
              "ast_structural_descriptor; print(json.dumps(ast_structural_descriptor(%r)))" % source)
    for seed in ("1", "78"):
        output = subprocess.check_output(
            [sys.executable, "-c", script], env={**os.environ, "PYTHONHASHSEED": seed}, text=True
        )
        assert json.loads(output) == before


def test_invalid_source_raises_syntax_error():
    with pytest.raises(SyntaxError):
        ast_structural_descriptor("def broken(:\n")


@pytest.mark.parametrize("source", [
    "return 1",
    "break",
    "continue",
    "def f(x, x): pass",
    "def f():\n    nonlocal missing\n",
    "await f()",
    "def f():\n    global x\n    x: int\n",
])
def test_contextual_syntax_errors_are_rejected(source):
    with pytest.raises(SyntaxError):
        ast_structural_descriptor(source)


def test_validation_does_not_execute_source():
    assert ast_structural_descriptor('raise RuntimeError("executed")')["vocabulary"] > 0


def test_headers_use_outer_scope_and_lambdas_interrupt_it():
    source = """\
def outer():
    @outer()
    def inner(x=outer()):
        return inner()
    return (lambda x=outer(): outer())
"""
    # Three calls in outer's headers/defaults, one in inner's body.
    assert ast_structural_descriptor(source)["recursion"] == 4 / 8


def test_match_conditional_expression_and_exception_handler():
    source = """\
try:
    match value:
        case 1:
            x = 1 if value else 0
except ValueError:
    pass
"""
    values = ast_structural_descriptor(source)
    assert values["branches"] == 3 / 16
    assert values["nesting"] == 2 / 8


def test_long_flat_expression_does_not_exhaust_visitor_stack():
    source = "+".join(["x"] * 400)
    compile(source, "<sum>", "exec")
    assert ast_structural_descriptor(source) == {
        "nesting": 0.0, "branches": 0.0, "loops": 0.0,
        "comprehensions": 0.0, "recursion": 0.0, "vocabulary": 2 / 64,
    }


def test_large_integer_literals_and_equal_values_in_different_bases():
    source = "0x" + "f" * 3600
    compile(source, "<hex>", "exec")
    assert ast_structural_descriptor(source)["vocabulary"] == 1 / 64
    # Equal integers share one token; bool remains a distinct literal type.
    assert ast_structural_descriptor("15; 0xf; 0b1111; True; 1")['vocabulary'] == 3 / 64


def test_deep_expression_keeps_scope_and_control_depth():
    expression = "+".join(["x"] * 400 + ["f()"])
    source = f"async def f(x):\n    if x:\n        return {expression}\n"
    result = ast_structural_descriptor(source)
    assert result == {
        "nesting": 1 / 8, "branches": 1 / 16, "loops": 0.0,
        "comprehensions": 0.0, "recursion": 1 / 8, "vocabulary": 3 / 64,
    }
