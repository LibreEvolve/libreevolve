"""Tests for the exact Ramanujan-graph and MAX-k-CUT gadget verifiers.

Every graph and gadget here is a classical or hand-built example with a
textbook spectrum or an easily derived value. None reproduces a published
result, and no test claims one.
"""
from __future__ import annotations

import ast
from fractions import Fraction
from itertools import product
import json
from pathlib import Path

import numpy as np
import pytest

from libreevolve.problems.benchmarks.tcs_hardness import (
    gadget_verifier as gv,
    ramanujan_verifier as rv,
    validate,
)
from libreevolve.problems.benchmarks.tcs_hardness.gadget_verifier import (
    odd_path_gadget,
    single_edge_gadget,
    verify_max_k_cut_gadget,
)
from libreevolve.problems.benchmarks.tcs_hardness.ramanujan_verifier import (
    certify_abs_bound,
    characteristic_polynomial,
    complete_bipartite_graph,
    complete_graph,
    count_real_roots,
    cycle_graph,
    heawood_graph,
    isolate_real_roots,
    petersen_graph,
    squarefree_factorization,
    verify_ramanujan_graph,
)

F = Fraction


def prism_graph(n: int) -> list[tuple[int, int]]:
    """``C_n x K_2``: 3-regular, nontrivial eigenvalues ``2cos(2 pi j/n) +- 1``."""

    return (
        [(i, (i + 1) % n) for i in range(n)]
        + [(n + i, n + (i + 1) % n) for i in range(n)]
        + [(i, n + i) for i in range(n)]
    )


def spectrum(result: rv.RamanujanVerification) -> dict[object, int]:
    return {
        (e.exact if e.exact is not None else e.polynomial, e.lower > 0): e.multiplicity
        for e in result.eigenvalues
    }


# --- polynomial core -----------------------------------------------------------


def test_sturm_counts_half_open_intervals() -> None:
    p = [F(-6), F(11), F(-6), F(1)]  # (x-1)(x-2)(x-3)
    assert count_real_roots(p, F(0)) == 3
    assert count_real_roots(p, F(1), F(3)) == 2  # (1, 3] holds 2 and 3
    assert count_real_roots(p, F(3)) == 0
    assert count_real_roots([F(5)], F(0)) == 0
    with pytest.raises(ValueError):
        count_real_roots([], F(0))


def test_squarefree_factorization_separates_multiplicities() -> None:
    # (x - 1)^3 (x + 2)^2 (x^2 - 2)
    p = [F(1)]
    for factor in ([F(-1), F(1)],) * 3 + ([F(2), F(1)],) * 2 + ([F(-2), F(0), F(1)],):
        p = rv._mul(p, factor)
    factors = squarefree_factorization(p)
    by_mult = {mult: poly for poly, mult in factors}
    assert set(by_mult) == {1, 2, 3}
    assert by_mult[3] == [F(-1), F(1)]
    assert by_mult[2] == [F(2), F(1)]
    assert by_mult[1] == [F(-2), F(0), F(1)]


def test_isolation_intervals_bracket_sqrt2() -> None:
    intervals = isolate_real_roots([F(-2), F(0), F(1)], precision_bits=40)
    assert len(intervals) == 2
    (lo1, hi1), (lo2, hi2) = intervals
    assert hi1 <= 0 <= lo2
    assert lo2 * lo2 < 2 <= hi2 * hi2 and hi2 - lo2 <= F(1, 2**40)
    assert lo1 * lo1 > 2 >= hi1 * hi1 and hi1 - lo1 <= F(1, 2**40)


def test_abs_bound_certificate_is_exact_at_the_boundary() -> None:
    q = [F(-8), F(0), F(1)]  # roots +-2 sqrt 2, i.e. lambda^2 = 8
    assert certify_abs_bound(q, F(8))
    assert not certify_abs_bound(q, F(8) - F(1, 10**30))
    assert certify_abs_bound([F(3)], F(0))


def test_characteristic_polynomial_matches_float_cross_check() -> None:
    edges = prism_graph(5)
    adjacency: list[list[int]] = [[] for _ in range(10)]
    matrix = np.zeros((10, 10), dtype=int)
    for u, v in edges:
        adjacency[u].append(v)
        adjacency[v].append(u)
        matrix[u, v] = matrix[v, u] = 1
    exact = characteristic_polynomial(adjacency)
    # Float coefficients are only a cross-check of the integer computation.
    assert exact == [int(round(c)) for c in np.poly(matrix)[::-1]]


# --- Ramanujan graphs ----------------------------------------------------------


def test_petersen_graph_is_ramanujan_with_exact_spectrum() -> None:
    result = verify_ramanujan_graph(10, petersen_graph())
    assert result.valid, result.issues
    assert (result.degree, result.edge_count, result.bipartite) == (3, 15, False)
    assert result.characteristic_polynomial == (48, -160, 120, 120, -165, -24, 75, 0, -15, 0, 1)
    assert [(e.exact, e.multiplicity) for e in result.eigenvalues] == [
        (F(-2), 4),
        (F(1), 5),
        (F(3), 1),
    ]
    assert result.second_eigenvalue is not None and result.second_eigenvalue.exact == 1
    assert result.nontrivial_lambda_upper == 2
    assert result.ramanujan_bound_squared == 8 and result.ramanujan is True


def test_heawood_graph_is_bipartite_ramanujan_with_algebraic_eigenvalues() -> None:
    result = verify_ramanujan_graph(14, heawood_graph())
    assert result.valid, result.issues
    assert result.bipartite is True and result.degree == 3
    exact = [(e.exact, e.multiplicity) for e in result.eigenvalues if e.exact is not None]
    assert exact == [(F(-3), 1), (F(3), 1)]
    irrational = [e for e in result.eigenvalues if e.exact is None]
    assert [e.polynomial for e in irrational] == [(-2, 0, 1), (-2, 0, 1)]
    assert [e.multiplicity for e in irrational] == [6, 6]
    neg, pos = irrational
    assert pos.lower ** 2 < 2 <= pos.upper ** 2
    assert neg.lower < 0 and (-neg.upper) ** 2 <= 2 < neg.lower ** 2
    assert result.second_eigenvalue == pos
    assert abs(pos.approx - 2 ** 0.5) < 1e-6
    assert result.ramanujan is True


@pytest.mark.parametrize(
    "n, edges, degree, bipartite",
    [
        (5, complete_graph(5), 4, False),
        (3, complete_graph(3), 2, False),
        (2, complete_graph(2), 1, True),
        (8, complete_bipartite_graph(4), 4, True),
        (7, cycle_graph(7), 2, False),
        (8, cycle_graph(8), 2, True),
        (16, prism_graph(8), 3, True),
    ],
)
def test_classical_baselines_are_ramanujan(
    n: int, edges: list[tuple[int, int]], degree: int, bipartite: bool
) -> None:
    result = verify_ramanujan_graph(n, edges)
    assert result.valid, result.issues
    assert result.degree == degree and result.bipartite is bipartite
    assert sum(e.multiplicity for e in result.eigenvalues) == n


def test_non_ramanujan_graph_is_detected_just_above_the_bound() -> None:
    # Prism over C_16: largest nontrivial eigenvalue 2cos(pi/8) + 1 ~ 2.848 > 2 sqrt 2.
    result = verify_ramanujan_graph(32, prism_graph(16))
    assert not result.valid
    assert result.ramanujan is False
    assert any("not Ramanujan" in issue for issue in result.issues)
    relaxed = verify_ramanujan_graph(32, prism_graph(16), require_ramanujan=False)
    assert relaxed.valid and relaxed.ramanujan is False
    assert relaxed.second_eigenvalue is not None
    assert 2.84 < relaxed.second_eigenvalue.approx < 2.85


def test_claimed_lambda_bound_is_certified() -> None:
    assert verify_ramanujan_graph(10, petersen_graph(), claimed_lambda_bound=2).valid
    assert verify_ramanujan_graph(10, petersen_graph(), claimed_lambda_bound="2").valid
    tight = verify_ramanujan_graph(10, petersen_graph(), claimed_lambda_bound="199/100")
    assert not tight.valid and "claimed_lambda_bound" in tight.issues[0]
    # Heawood: nontrivial |lambda| = sqrt 2, so 141/100 fails and 142/100 holds.
    assert not verify_ramanujan_graph(14, heawood_graph(), claimed_lambda_bound="141/100").valid
    assert verify_ramanujan_graph(14, heawood_graph(), claimed_lambda_bound="142/100").valid
    negative = verify_ramanujan_graph(10, petersen_graph(), claimed_lambda_bound=-1)
    assert not negative.valid and "non-negative" in negative.issues[0]


def test_non_regular_graph_is_rejected() -> None:
    star = [(0, i) for i in range(1, 5)]
    result = verify_ramanujan_graph(5, star)
    assert not result.valid and not result.regular
    assert "not regular" in result.issues[0]
    assert result.eigenvalues == () and result.ramanujan is None


def test_disconnected_graph_is_rejected() -> None:
    two_triangles = cycle_graph(3) + [(3 + u, 3 + v) for u, v in cycle_graph(3)]
    result = verify_ramanujan_graph(6, two_triangles)
    assert not result.valid and result.regular and not result.connected
    assert "disconnected: 2 components" in result.issues[0]
    isolated = verify_ramanujan_graph(3, [])
    assert not isolated.valid and any("degree must be" in i for i in isolated.issues)


@pytest.mark.parametrize(
    "n, edges, message",
    [
        (4, [(0, 0), (1, 2), (2, 3), (3, 1)], "loop"),
        (3, [(0, 1), (1, 0), (1, 2), (2, 0)], "repeats"),
        (3, [(0, 1), (1, 3)], "outside"),
        (1, [], "at least 2"),
        (rv.MAX_VERTICES + 1, [], "at most"),
        (3, [(0, 1, 2)], "exactly 2"),
        (3, "01", "sequence"),
        (3, [(0, True)], "integer"),
        (3.0, [(0, 1)], "integer"),
        (3, [(0, 1.0)], "integer"),
    ],
)
def test_malformed_graphs_fail_closed(n: object, edges: object, message: str) -> None:
    result = verify_ramanujan_graph(n, edges)
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues


def test_numpy_edge_arrays_are_accepted() -> None:
    edges = np.array(petersen_graph(), dtype=np.int64)
    assert verify_ramanujan_graph(np.int64(10), edges).valid


def test_ramanujan_verification_is_deterministic_and_json_safe() -> None:
    first = verify_ramanujan_graph(14, heawood_graph()).to_record()
    second = verify_ramanujan_graph(14, list(reversed(heawood_graph()))).to_record()
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert first["schema"] == rv.RECORD_SCHEMA
    assert F(first["eigenvalues"][2]["upper"]) ** 2 >= 2 > F(first["eigenvalues"][2]["lower"]) ** 2


# --- MAX-k-CUT gadgets ---------------------------------------------------------


@pytest.mark.parametrize("k", [2, 3, 5])
def test_single_edge_gadget(k: int) -> None:
    result = verify_max_k_cut_gadget(**single_edge_gadget(k))
    assert result.valid, result.issues
    assert (result.completeness, result.soundness, result.gap, result.ratio) == (1, 0, 1, 0)
    assert result.uniform_completeness is True
    assert result.assignments_checked == k * k


@pytest.mark.parametrize("length", [1, 3, 5, 7])
def test_odd_path_gadget_values(length: int) -> None:
    result = verify_max_k_cut_gadget(**odd_path_gadget(length))
    assert result.valid, result.issues
    assert result.completeness == length and result.soundness == length - 1
    assert result.ratio == F(length - 1, length)
    assert result.assignments_checked == 2 ** (length + 1)
    # The witnesses are real labelings with the reported values.
    edges = odd_path_gadget(length)["edges"]
    for witness, value in (
        (result.completeness_witness, result.completeness),
        (result.soundness_witness, result.soundness),
    ):
        assert sum(witness[u] != witness[v] for u, v in edges) == value
    assert result.completeness_witness[0] != result.completeness_witness[1]
    assert result.soundness_witness[0] == result.soundness_witness[1]
    with pytest.raises(ValueError):
        odd_path_gadget(2)


def test_triangle_gadget_for_not_all_equal() -> None:
    nae = [t for t in product(range(2), repeat=3) if len(set(t)) > 1]
    result = verify_max_k_cut_gadget(2, 3, 0, nae, [[0, 1], [1, 2], [0, 2]])
    assert result.valid
    assert (result.completeness, result.soundness) == (2, 0)


def test_rational_weights_are_exact_and_non_uniform_completeness_is_reported() -> None:
    # Source "x0 != x1 or x0 != x2" over k=2; weights 1/3 and 1/2.
    accepting = [t for t in product(range(2), repeat=3) if t[0] != t[1] or t[0] != t[2]]
    edges = [[0, 1, "1/3"], [0, 2, F(1, 2)]]
    result = verify_max_k_cut_gadget(2, 3, 0, accepting, edges)
    assert result.valid
    assert result.completeness == F(1, 3) and result.soundness == 0
    assert result.uniform_completeness is False
    assert result.total_weight == F(5, 6)
    assert result.to_record()["completeness"] == "1/3"


def test_gadget_without_gap_is_invalid() -> None:
    # Auxiliary edge only: every primary assignment reaches value 1.
    result = verify_max_k_cut_gadget(2, 2, 1, [(0, 1), (1, 0)], [[0, 2]])
    assert not result.valid
    assert result.completeness == result.soundness == 1
    assert "no gap" in result.issues[0]


def test_gadget_claims_are_checked() -> None:
    gadget = odd_path_gadget(3)
    ok = verify_max_k_cut_gadget(
        **gadget, claimed_completeness=3, claimed_soundness=2, claimed_ratio="2/3"
    )
    assert ok.valid
    for claim, message in (
        ({"claimed_completeness": "31/10"}, "claimed_completeness"),
        ({"claimed_soundness": "19/10"}, "claimed_soundness"),
        ({"claimed_ratio": "66/100"}, "claimed_ratio"),
    ):
        result = verify_max_k_cut_gadget(**gadget, **claim)
        assert not result.valid and message in result.issues[0]


@pytest.mark.parametrize(
    "args, message",
    [
        ((1, 2, 0, [(0, 0)], [[0, 1]]), "k must"),
        ((gv.MAX_ALPHABET + 1, 2, 0, [(0, 1)], [[0, 1]]), "k must"),
        ((2, 0, 2, [], [[0, 1]]), "primary must"),
        ((2, 2, -1, [(0, 1)], [[0, 1]]), "primary must"),
        ((2, 2, 19, [(0, 1)], [[0, 1]]), "labelings"),
        ((2, 2, 0, [], [[0, 1]]), "accepts no"),
        ((2, 1, 0, [(0,), (1,)], [[0, 0]]), "rejects no"),
        ((2, 2, 0, [(0, 2)], [[0, 1]]), "outside 0..1"),
        ((2, 2, 0, [(0, 1, 0)], [[0, 1]]), "must have 2"),
        ((2, 2, 0, [(0, 1), (0, 1)], [[0, 1]]), "repeats"),
        ((2, 2, 0, [(0, 1)], []), "at least one edge"),
        ((2, 2, 0, [(0, 1)], [[0, 0]]), "loop"),
        ((2, 2, 0, [(0, 1)], [[0, 2]]), "outside 0..1"),
        ((2, 2, 0, [(0, 1)], [[0, 1, 0]]), "positive"),
        ((2, 2, 0, [(0, 1)], [[0, 1, "x"]]), "exact rational"),
        ((2, 2, 0, [(0, 1)], [[0, 1, float("nan")]]), "finite"),
        ((2, 2, 0, [(0, 1)], [[0]]), "[u, v]"),
        ((True, 2, 0, [(0, 1)], [[0, 1]]), "integer"),
    ],
)
def test_malformed_gadgets_fail_closed(args: tuple, message: str) -> None:
    result = verify_max_k_cut_gadget(*args)
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues


def test_gadget_int64_guard() -> None:
    result = verify_max_k_cut_gadget(2, 2, 0, [(0, 1), (1, 0)], [[0, 1, 2**62]])
    assert not result.valid and "too large" in result.issues[0]


# --- records and CLI -----------------------------------------------------------


def test_records_round_trip_through_json() -> None:
    records = [
        validate.ramanujan_record(10, petersen_graph(), claimed_lambda_bound=F(2)),
        validate.ramanujan_record(14, heawood_graph()),
        validate.gadget_record(odd_path_gadget(5), claimed_ratio=F(4, 5)),
        validate.gadget_record(single_edge_gadget(3)),
    ]
    for record in records:
        report = validate.verify_construction_record(json.loads(json.dumps(record)))
        assert report.valid, report.issues
        summary = json.loads(json.dumps(report.to_record()))
        assert summary["schema"] == validate.REPORT_SCHEMA
        assert summary["details"]["valid"] is True


def test_report_records_failures() -> None:
    record = validate.ramanujan_record(32, prism_graph(16))
    assert not validate.verify_construction_record(record).valid
    record["require_ramanujan"] = False
    assert validate.verify_construction_record(record).valid


@pytest.mark.parametrize(
    "record, message",
    [
        ([], "mapping"),
        ({"schema": "other"}, "schema"),
        ({"schema": validate.CONSTRUCTION_SCHEMA, "version": 2}, "version"),
        ({"schema": validate.CONSTRUCTION_SCHEMA, "version": True}, "version"),
        ({"schema": validate.CONSTRUCTION_SCHEMA, "version": 1, "problem": "tsp"}, "problem"),
        (
            {"schema": validate.CONSTRUCTION_SCHEMA, "version": 1, "problem": "ramanujan_graph", "extra": 1},
            "unknown fields",
        ),
        (
            {
                "schema": validate.CONSTRUCTION_SCHEMA,
                "version": 1,
                "problem": "ramanujan_graph",
                "n": 3,
                "edges": cycle_graph(3),
                "require_ramanujan": "yes",
            },
            "boolean",
        ),
        (
            {"schema": validate.CONSTRUCTION_SCHEMA, "version": 1, "problem": "max_k_cut_gadget"},
            "integer",
        ),
    ],
)
def test_malformed_records_fail_closed(record: object, message: str) -> None:
    report = validate.verify_construction_record(record)
    assert not report.valid
    assert any(message in issue for issue in report.issues), report.issues


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps(validate.ramanujan_record(10, petersen_graph())), encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(validate.ramanujan_record(32, prism_graph(16))), encoding="utf-8")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")

    assert validate.main([str(good)]) == 0
    line = json.loads(capsys.readouterr().out.strip())
    assert line["valid"] is True and line["problem"] == "ramanujan_graph"
    assert validate.main([str(good), str(bad)]) == 1
    capsys.readouterr()
    assert validate.main([str(broken)]) == 2
    assert "cannot read record" in capsys.readouterr().err


# --- hygiene -------------------------------------------------------------------


@pytest.mark.parametrize("module", [rv, gv, validate])
def test_modules_import_no_search_or_llm_code(module: object) -> None:
    source = Path(module.__file__).read_text(encoding="utf-8")  # type: ignore[attr-defined]
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module)
    assert not any(name.startswith("libreevolve") for name in imported), imported
    assert "linalg" not in source  # no floating eigen-solver decides a verdict
