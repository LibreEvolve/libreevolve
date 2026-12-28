"""Offline validation of declared work dependencies."""

import random

import pytest

from libreevolve.tools.dependency_dag import validate_dependencies


def test_diamond_and_disconnected_roots_have_stable_order():
    declarations = [("end", ["left", "right"]), ("right", ["root"]),
                    ("other", []), ("left", ["root"]), ("root", [])]
    result = validate_dependencies(declarations)
    assert result.valid
    assert result.order == ("other", "root", "left", "right", "end")
    assert not result.diagnostics
    assert not result.blocked
    assert validate_dependencies([]).order == ()


def test_all_errors_and_cycle_members_are_reported():
    declarations = [
        ("a", ["b", "missing", "missing"]), ("b", ["a"]),
        ("a", ["a", "b"]), ("tail", ["a"]), ("later", ["tail"]),
        ("c", ["d"]), ("d", ["c"]), ("self", ["self"]),
        ("free", []),
    ]
    result = validate_dependencies(declarations)
    assert not result.valid
    assert result.order is None
    assert [(d.code, d.items) for d in result.diagnostics] == [
        ("duplicate_id", ("a",)),
        ("repeated_edge", ("a", "b")),
        ("repeated_edge", ("a", "missing")),
        ("missing_parent", ("a", "missing")),
        ("self_reference", ("a",)),
        ("self_reference", ("self",)),
        ("cycle", ("a", "b")),
        ("cycle", ("c", "d")),
        ("cycle", ("self",)),
    ]
    assert result.blocked == ("later", "tail")
    shuffled = declarations.copy()
    random.Random(43).shuffle(shuffled)
    assert validate_dependencies([(name, list(reversed(parents))) for name, parents in shuffled]) == result


def test_long_chain_and_long_cycle_do_not_recurse():
    size = 5000
    chain = [(f"n{i:05}", [f"n{i-1:05}"] if i else []) for i in range(size)]
    result = validate_dependencies(reversed(chain))
    assert result.valid
    assert result.order == tuple(name for name, _ in chain)
    cycle = chain + [("n00000", [f"n{size-1:05}"])]
    result = validate_dependencies(cycle)
    assert not result.valid
    assert ("cycle", tuple(name for name, _ in chain)) in [(d.code, d.items) for d in result.diagnostics]
    assert not result.blocked


@pytest.mark.parametrize("declarations", [
    [("", [])], [("x", [""])], [("x", "parent")], [(1, [])], [("x", [None])],
])
def test_malformed_inputs_fail_closed(declarations):
    with pytest.raises(ValueError):
        validate_dependencies(declarations)
