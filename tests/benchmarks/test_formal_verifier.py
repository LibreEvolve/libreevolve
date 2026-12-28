"""Offline proofs, refutations and bounded failure cases."""

import builtins

import pytest

from libreevolve.problems.benchmarks.formal_verifier import (
    bitvector_equivalent,
    polynomial_equivalent,
)


def test_polynomial_identity_and_counterexample():
    left = [(1, (2,)), (2, (1,)), (1, (0,))]
    right = [(1, (0,)), (1, (2,)), (2, (1,))]
    assert polynomial_equivalent(left, right, ("x",)).status == "equivalent"
    result = polynomial_equivalent(left, [(1, (2,))], ("x",))
    assert result.status == "different"
    assert result.counterexample == {"x": 0}


def test_polynomial_cap_and_invalid():
    assert (
        polynomial_equivalent([(1, (2,))], [], ("x",), work_cap=1).status
        == "inconclusive"
    )
    for terms in [[(True, (1,))], [(1, (-1,))], [(1, (1, 2))], "x+1"]:
        with pytest.raises(ValueError):
            polynomial_equivalent(terms, [], ("x",))


def test_bitvectors_wrap_and_refute_reproducibly():
    x = ("var", "x")
    one = ("const", 1)
    wrap = ("add", x, one)
    assert (
        bitvector_equivalent(wrap, ("sub", x, ("const", 15)), ("x",), 4).status
        == "equivalent"
    )
    first = bitvector_equivalent(wrap, x, ("x",), 4)
    assert first.status == "different" and first.counterexample == {"x": 0}
    assert first == bitvector_equivalent(wrap, x, ("x",), 4)
    assert (
        bitvector_equivalent(("not", x), ("xor", x, ("const", 15)), ("x",), 4).status
        == "equivalent"
    )


@pytest.mark.parametrize("width", [0, -1, 33, True, 1.5])
def test_invalid_width(width):
    with pytest.raises(ValueError):
        bitvector_equivalent(("const", 0), ("const", 0), (), width)


def test_invalid_expressions_and_cap():
    x = ("var", "x")
    assert (
        bitvector_equivalent(x, x, ("x",), 4, work_cap=2, backend="exact").status
        == "inconclusive"
    )
    for bad in [("var", "y"), ("eval", "x"), "x", ("const", True), ("add", x)]:
        with pytest.raises(ValueError):
            bitvector_equivalent(bad, x, ("x",), 4)
    for cap in [0, True, -1, 1000001]:
        with pytest.raises(ValueError):
            bitvector_equivalent(x, x, ("x",), 4, work_cap=cap)


def test_sympy_work_cap_only_limits_witness_search():
    pytest.importorskip("sympy")
    square = [(1, (2,))]
    for right, expected in [(square, "equivalent"), ([], "inconclusive")]:
        result = polynomial_equivalent(
            square, right, ("x",), backend="symbolic", work_cap=1
        )
        assert result.method == "sympy"
        assert result.status == expected


def test_optional_symbolic_modes():
    pytest.importorskip("sympy")
    pytest.importorskip("z3")
    assert (
        polynomial_equivalent(
            [(2, (1,))], [(1, (1,)), (1, (1,))], ("x",), backend="symbolic"
        ).status
        == "equivalent"
    )
    x = ("var", "x")
    assert (
        bitvector_equivalent(
            ("xor", x, x), ("const", 0), ("x",), 8, work_cap=1, backend="symbolic"
        ).status
        == "equivalent"
    )
    result = bitvector_equivalent(
        x, ("const", 3), ("x",), 8, work_cap=1, backend="symbolic"
    )
    assert result.status == "different" and result.counterexample == {"x": 0}


def test_missing_optional_packages(monkeypatch):
    original = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name in {"sympy", "z3"}:
            raise ImportError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    assert polynomial_equivalent([], [], (), backend="symbolic").status == "unavailable"
    x = ("var", "x")
    assert (
        bitvector_equivalent(x, x, ("x",), 4, work_cap=1, backend="symbolic").status
        == "unavailable"
    )
    assert bitvector_equivalent(x, x, ("x",), 4, work_cap=1).status == "unavailable"
    assert bitvector_equivalent(x, x, ("x",), 4).status == "equivalent"


def test_constant_width_32_and_other_operations():
    assert (
        bitvector_equivalent(("const", -1), ("const", 2**32 - 1), (), 32).status
        == "equivalent"
    )
    x, y = ("var", "x"), ("var", "y")
    assert (
        bitvector_equivalent(("and", x, y), ("and", y, x), ("x", "y"), 2).status
        == "equivalent"
    )
    assert (
        bitvector_equivalent(("or", x, y), ("or", y, x), ("x", "y"), 2).status
        == "equivalent"
    )
    assert (
        bitvector_equivalent(("mul", x, y), ("mul", y, x), ("x", "y"), 2).status
        == "equivalent"
    )


def test_symbolic_unknown_is_inconclusive(monkeypatch):
    z3 = pytest.importorskip("z3")

    class UnknownSolver:
        def set(self, **kwargs):
            self.timeout = kwargs["timeout"]

        def add(self, *args):
            pass

        def check(self):
            assert self.timeout == 1000
            return z3.unknown

    monkeypatch.setattr(z3, "Solver", UnknownSolver)
    x = ("var", "x")
    assert (
        bitvector_equivalent(x, x, ("x",), 8, backend="symbolic").status
        == "inconclusive"
    )
