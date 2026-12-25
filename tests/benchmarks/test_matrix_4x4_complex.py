"""Offline tests for the bundled 4x4 complex matrix-multiplication problem (#341).

The positive controls are the bundled standard 64-multiplication seed and the
49-multiplication Strassen-squared scheme, which these tests *build* from
Strassen's published 2x2 formulas (V. Strassen, "Gaussian elimination is not
optimal", Numerische Mathematik 13, 354-356, 1969) by a Kronecker product;
it is not shipped in the problem directory. No 48-multiplication scheme is
shipped or embedded anywhere. Every verdict is cross-checked against the
independent #280 tensor-rank witness verifier over the Gaussian rationals.
"""

from __future__ import annotations

from fractions import Fraction
import importlib.util
import itertools
import json
from pathlib import Path

import pytest

from libreevolve import cli_benchmarks as bench
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.problems.benchmarks.tensor_rank_witness import (
    TensorRankWitness,
    verify_witness,
)
from libreevolve.problems.loader import load_problem

EXAMPLE = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples/matrix_4x4_complex"
_SPEC = importlib.util.spec_from_file_location("matrix_4x4_complex_validate", EXAMPLE / "validate.py")
assert _SPEC is not None and _SPEC.loader is not None
validator = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validator)

SEED = (EXAMPLE / "initial_programs" / "seed.py").read_text(encoding="utf-8")
ALL_REASONS = {reason.value for reason in validator.Rejection}

# Strassen 1969, 2x2, row-major (x11, x12, x21, x22); each term is [u, v, w].
STRASSEN_2X2 = [
    [[1, 0, 0, 1], [1, 0, 0, 1], [1, 0, 0, 1]],
    [[0, 0, 1, 1], [1, 0, 0, 0], [0, 0, 1, -1]],
    [[1, 0, 0, 0], [0, 1, 0, -1], [0, 1, 0, 1]],
    [[0, 0, 0, 1], [-1, 0, 1, 0], [1, 0, 1, 0]],
    [[1, 1, 0, 0], [0, 0, 0, 1], [-1, 1, 0, 0]],
    [[-1, 0, 1, 0], [1, 1, 0, 0], [0, 0, 0, 1]],
    [[0, 1, 0, -1], [0, 0, 1, 1], [1, 0, 0, 0]],
]


def _run(source: str) -> object:
    namespace: dict = {}
    exec(compile(source, "<candidate>", "exec"), namespace)  # noqa: S102
    return namespace["solve"](4)


def _scheme(terms: list) -> dict:
    return {"multiplications": len(terms), "terms": terms}


def _program(raw: object) -> str:
    return f"def solve(n=4):\n    return {raw!r}\n"


def _reason(raw: object, probes=None) -> str | None:
    return validator.verify(raw, probes)["reason"]


def _kron_factor(outer: list, inner: list) -> list:
    """Combine a 2x2 block factor with a 2x2 entry factor into a 4x4 factor.

    Entry ``(r, c)`` of a 4x4 matrix lives in block ``(r // 2, c // 2)`` at
    position ``(r % 2, c % 2)`` inside it.
    """
    out = [0] * 16
    for r in range(4):
        for c in range(4):
            out[r * 4 + c] = outer[(r // 2) * 2 + c // 2] * inner[(r % 2) * 2 + c % 2]
    return out


def strassen_squared() -> list:
    """Strassen's scheme on 2x2 blocks of 2x2 blocks: 7 * 7 = 49 terms."""
    return [
        [_kron_factor(U, u), _kron_factor(V, v), _kron_factor(W, w)]
        for (U, V, W), (u, v, w) in itertools.product(STRASSEN_2X2, STRASSEN_2X2)
    ]


def naive_terms() -> list:
    return _run(SEED)["terms"]  # type: ignore[index]


def complex_rotated_naive() -> list:
    """The standard scheme with u scaled by i, v by -i and w by 1: exact over C."""
    terms = []
    for u, v, w in naive_terms():
        terms.append(
            [
                [[0, x] for x in u],
                [[0, -x] for x in v],
                w,
            ]
        )
    return terms


def complex_halves_naive() -> list:
    """Each standard term split as (1+i)/2 and (1-i): ((1+i)/2)(1-i) = 1."""
    terms = []
    for u, v, w in naive_terms():
        terms.append(
            [
                [["1/2", "1/2"] if x else 0 for x in u],
                [[1, -1] if x else 0 for x in v],
                w,
            ]
        )
    return terms


def _witness_valid(terms: list) -> bool:
    """Independent cross-check with the #280 verifier over the Gaussian rationals."""

    def g(value):
        return value if isinstance(value, list) else [value, 0]

    u = [[g(c) for c in term[0]] for term in terms]
    v = [[g(c) for c in term[1]] for term in terms]
    w = [[g(c) for c in term[2]] for term in terms]
    return verify_witness(TensorRankWitness.from_factors(4, 4, 4, u, v, w), "C").valid


# --- loading and positive controls ------------------------------------------


def test_example_loads_and_satisfies_evaluate_contract():
    problem = load_problem(EXAMPLE)
    assert problem.name == "matrix_4x4_complex"
    assert problem.primary_metric == "inverse_rank"
    assert len(problem.initial_programs) == 1
    preflight_evaluator_contracts(problem)


def test_problem_directory_ships_only_the_naive_seed():
    files = sorted(p.relative_to(EXAMPLE).as_posix() for p in EXAMPLE.rglob("*") if p.is_file())
    files = [f for f in files if "__pycache__" not in f]
    assert files == [
        "README.md",
        "initial_programs/seed.py",
        "metrics.yaml",
        "task_description.txt",
        "validate.py",
    ]
    assert _run(SEED)["multiplications"] == 64  # type: ignore[index]


@pytest.mark.parametrize(
    ("builder", "rank"),
    [
        (naive_terms, 64),
        (strassen_squared, 49),
        (complex_rotated_naive, 64),
        (complex_halves_naive, 64),
    ],
)
def test_valid_schemes_are_accepted_and_agree_with_independent_verifier(builder, rank):
    terms = builder()
    assert len(terms) == rank
    verdict = validator.verify(_scheme(terms))
    assert verdict["is_valid"] is True and verdict["reason"] is None, verdict
    assert verdict["multiplications"] == rank
    assert verdict["inverse_rank"] == 1.0 / rank
    assert verdict["tensor_checked"] is True
    assert verdict["meets_target"] is False  # nothing here reaches 48
    assert len(verdict["scheme_sha256"]) == 64
    assert _witness_valid(terms) is True
    json.dumps(verdict, allow_nan=False)


def test_strassen_squared_matches_the_standard_product_on_probes():
    terms = validator.parse_scheme(_scheme(strassen_squared()))
    assert validator.check_scheme(terms) == 49
    for a, b in validator.probe_cases():
        want = validator.standard_product(a, b)
        assert any(entry[1] != 0 for entry in want)  # the probes are genuinely complex
        assert len(want) == 16


def test_seed_through_real_cascade_evaluator():
    result = CascadeEvaluator(load_problem(EXAMPLE)).evaluate(SEED, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"inverse_rank": 1.0 / 64, "is_valid": True}
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs["reason"] is None and outputs["multiplications"] == 64
    assert outputs["meets_target"] is False


def test_strassen_squared_through_evaluate():
    metrics = validator.evaluate(_program(_scheme(strassen_squared())))
    assert metrics["is_valid"] is True
    assert metrics["inverse_rank"] == 1.0 / 49
    assert set(metrics) == {"inverse_rank", "is_valid", "outputs"}


def test_meets_target_only_from_a_verified_scheme(monkeypatch):
    # A hypothetical lower target shows the flag follows the recomputed count,
    # never a claim: 49 terms meet "<= 49" only because they verified exactly.
    monkeypatch.setattr(validator, "TARGET_RANK", 49)
    assert validator.verify(_scheme(strassen_squared()))["meets_target"] is True
    claimed = _scheme(strassen_squared()[:48])
    verdict = validator.verify(claimed)
    assert verdict["is_valid"] is False and verdict["meets_target"] is False
    assert verdict["reason"] == "product_mismatch"


def test_scheme_digest_is_canonical_over_equal_exact_values():
    ints = validator.parse_scheme(_scheme(naive_terms()))
    strings = validator.parse_scheme(
        _scheme([[[str(x) for x in f] for f in term] for term in naive_terms()])
    )
    fractions = validator.parse_scheme(
        _scheme([[[Fraction(x) for x in f] for f in term] for term in naive_terms()])
    )
    assert validator.scheme_digest(ints) == validator.scheme_digest(strings)
    assert validator.scheme_digest(ints) == validator.scheme_digest(fractions)


def test_target_tensor_has_64_unit_entries():
    entries = validator.target_entries()
    assert len(entries) == 64
    assert (0, 0, 0) in entries and (1, 4, 0) in entries and (15, 15, 15) in entries


# --- negative tests: each fails with a typed reason --------------------------


def test_wrong_scheme_is_rejected():
    terms = naive_terms()
    terms[5] = [terms[5][0], terms[6][1], terms[5][2]]
    verdict = validator.verify(_scheme(terms))
    assert verdict["is_valid"] is False
    assert verdict["reason"] == "product_mismatch"
    assert verdict["inverse_rank"] == 0.0 and verdict["multiplications"] is None
    assert _witness_valid(terms) is False


def test_dropping_a_term_is_rejected():
    terms = strassen_squared()[1:]
    assert _reason(_scheme(terms)) == "product_mismatch"
    assert _witness_valid(terms) is False


def test_error_invisible_to_probes_is_caught_by_the_tensor_check():
    zero = tuple((0, 0) for _ in range(16))
    terms = naive_terms()
    terms[0] = [terms[0][0], terms[0][1], terms[4][2]]  # C11 -> C12
    assert _reason(_scheme(terms), probes=((zero, zero),)) == "tensor_mismatch"


def test_float_near_miss_is_rejected_as_non_exact():
    # 0.1 + 0.2 - 0.3 + 1 == 1.0000000000000000555...; a tolerance check passes it.
    near_one = 0.1 + 0.2 - 0.3 + 1.0
    assert abs(near_one - 1.0) < 1e-12
    terms = naive_terms()
    terms[0] = [[near_one if x else 0 for x in terms[0][0]], terms[0][1], terms[0][2]]
    assert _reason(_scheme(terms)) == "non_exact_coefficient"
    rotated = complex_rotated_naive()
    rotated[0][0] = [complex(0, x) for x in naive_terms()[0][0]]
    assert _reason(_scheme(rotated)) == "non_exact_coefficient"


def test_exact_near_miss_within_float_tolerance_is_rejected():
    # The (1+i)/2 split with one part off by 1/16: allclose(atol=0.1) would
    # accept the reconstructed tensor, exact comparison does not.
    terms = complex_halves_naive()
    terms[0][0] = [["1/2", "9/16"] if x else 0 for x in naive_terms()[0][0]]
    verdict = validator.verify(_scheme(terms))
    assert verdict["reason"] == "product_mismatch"
    assert _witness_valid(terms) is False


@pytest.mark.parametrize("declared", [48, 63, 65, 0, -1])
def test_miscounted_multiplications_are_rejected(declared):
    raw = {"multiplications": declared, "terms": naive_terms()}
    assert _reason(raw) == "multiplication_count_mismatch"


def test_zero_factor_terms_cannot_pad_the_count():
    terms = naive_terms() + [[[0] * 16, [1] + [0] * 15, [1] + [0] * 15]]
    assert _reason(_scheme(terms[:64])) is None
    assert _reason(_scheme(terms)) == "term_count_out_of_range"
    padded = strassen_squared() + [[[0] * 16, [1] + [0] * 15, [1] + [0] * 15]]
    assert _reason(_scheme(padded)) == "zero_factor"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "malformed_output"),
        ([], "malformed_output"),
        ("terms", "malformed_output"),
        ({"terms": []}, "malformed_output"),
        ({"multiplications": 1, "terms": [], "score": 1}, "malformed_output"),
        ({"multiplications": "64", "terms": [[[1], [1], [1]]]}, "malformed_output"),
        ({"multiplications": True, "terms": [[[1], [1], [1]]]}, "malformed_output"),
        ({"multiplications": 1, "terms": "abc"}, "malformed_output"),
        ({"multiplications": 0, "terms": []}, "term_count_out_of_range"),
        ({"multiplications": 1, "terms": [[[1] * 16, [1] * 16]]}, "malformed_output"),
        ({"multiplications": 1, "terms": [[[1] * 16, [1] * 16, 5]]}, "malformed_output"),
        ({"multiplications": 1, "terms": [[[1] * 15, [1] * 16, [1] * 16]]}, "wrong_factor_length"),
        ({"multiplications": 1, "terms": [[[[1, 2, 3]] * 16, [1] * 16, [1] * 16]]}, "malformed_output"),
        ({"multiplications": 1, "terms": [[[True] * 16, [1] * 16, [1] * 16]]}, "non_exact_coefficient"),
        ({"multiplications": 1, "terms": [[["1/0"] * 16, [1] * 16, [1] * 16]]}, "non_exact_coefficient"),
        ({"multiplications": 1, "terms": [[["1e3"] * 16, [1] * 16, [1] * 16]]}, "non_exact_coefficient"),
        ({"multiplications": 1, "terms": [[[17] * 16, [1] * 16, [1] * 16]]}, "coefficient_out_of_range"),
        ({"multiplications": 1, "terms": [[[[0, "1/17"]] * 16, [1] * 16, [1] * 16]]}, "coefficient_out_of_range"),
    ],
)
def test_malformed_outputs_have_typed_reasons(raw, reason):
    verdict = validator.verify(raw)
    assert verdict["reason"] == reason
    assert verdict["reason"] in ALL_REASONS
    assert verdict["is_valid"] is False and verdict["inverse_rank"] == 0.0


def test_hostile_container_is_malformed_not_a_crash():
    class Exploding(list):
        def __iter__(self):
            raise RuntimeError("boom")

    raw = {"multiplications": 1, "terms": [[Exploding([1] * 16), [1] * 16, [1] * 16]]}
    assert _reason(raw) == "malformed_output"


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("def solve(n=4)\n", "candidate_load_failed"),
        ("raise SystemExit(0)\n", "candidate_load_failed"),
        ("x = 1\n", "missing_solve"),
        ("def solve(n=4):\n    raise ValueError('no')\n", "candidate_raised"),
        ("def solve(n=4):\n    return [1, 2]\n", "malformed_output"),
    ],
)
def test_evaluate_reports_typed_reasons(source, reason):
    metrics = validator.evaluate(source)
    assert metrics["is_valid"] is False and metrics["inverse_rank"] == 0.0
    assert metrics["outputs"]["reason"] == reason


# --- reference verifier and benchmark registration ---------------------------


def test_reference_protocol_scores_json_outputs():
    assert validator.reference_cases("unused") == [4]
    good = json.loads(json.dumps(_scheme(strassen_squared())))
    scored = validator.reference_score("unused", [4], [good])
    assert scored["is_valid"] is True and scored["score"] == 1.0 / 49
    assert scored["multiplications"] == 49 and scored["meets_target"] is False
    bad = validator.reference_score("unused", [4], [{"multiplications": 49, "terms": []}])
    assert bad["is_valid"] is False and bad["reason"] == "term_count_out_of_range"
    assert validator.reference_score("unused", [4], [])["reason"] == "malformed_output"


def test_benchmark_is_registered_with_quality_threshold():
    spec = bench.get_benchmark("matrix_4x4_complex")
    assert spec.problem in bench.registered_problems()
    assert spec.min_score == 1.0 / 64 and spec.min_score_inclusive is True
    assert spec.fixture_dirs == ()


def test_benchmark_verify_accepts_seed_with_receipt():
    spec = bench.get_benchmark("matrix_4x4_complex")
    result = bench.verify_benchmark(spec, bench.seed_workspace(spec), timeout_sec=60)
    verdict = bench.BenchmarkVerdict(spec, result)
    assert verdict.validity_passed and verdict.quality_passed and verdict.accepted
    assert result.score == 1.0 / 64
    assert len(result.receipt_digest) == 64


def test_benchmark_verify_accepts_strassen_squared_and_rejects_wrong_scheme():
    spec = bench.get_benchmark("matrix_4x4_complex")
    good = CandidateWorkspace.from_code(_program(_scheme(strassen_squared())))
    accepted = bench.BenchmarkVerdict(spec, bench.verify_benchmark(spec, good, timeout_sec=60))
    assert accepted.accepted and accepted.result.score == 1.0 / 49
    wrong = CandidateWorkspace.from_code(_program(_scheme(strassen_squared()[:48])))
    rejected = bench.BenchmarkVerdict(spec, bench.verify_benchmark(spec, wrong, timeout_sec=60))
    assert not rejected.accepted and not rejected.validity_passed


def test_reference_bundle_holds_only_the_verifier(tmp_path):
    spec = bench.get_benchmark("matrix_4x4_complex")
    bench.build_reference_bundle(spec, tmp_path / "bundle")
    assert sorted(p.name for p in (tmp_path / "bundle").iterdir()) == [
        bench.REFERENCE_VERIFIER_NAME
    ]


@pytest.mark.parametrize(("builder", "valid"), [(strassen_squared, True), (naive_terms, True)])
def test_agrees_with_matrix_certification_module_when_available(builder, valid):
    # Third independent check via the #262 certifier; skipped until it lands.
    certification = pytest.importorskip("libreevolve.problems.benchmarks.matrix_certification")
    terms = builder()

    def g(value):
        return value if isinstance(value, list) else [value, 0]

    record = {
        "schema": "libreevolve.matrix_decomposition.v1",
        "n": 4,
        "m": 4,
        "p": 4,
        "field": "C",
        "claimed_rank": len(terms),
        "u": [[g(c) for c in t[0]] for t in terms],
        "v": [[g(c) for c in t[1]] for t in terms],
        "w": [[g(c) for c in t[2]] for t in terms],
    }
    certificate = certification.certify_record(record)
    assert certificate.certified is valid
    assert validator.verify(_scheme(terms))["is_valid"] is valid
    bounded = certification.certify_record(record, max_rank=validator.TARGET_RANK)
    assert bounded.certified is False  # neither control reaches 48
    assert bounded.reason == certification.CertificationFailure.RANK_EXCEEDS_BOUND
