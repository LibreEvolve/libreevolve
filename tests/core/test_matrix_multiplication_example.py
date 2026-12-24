"""Offline tests for the bundled 2x2 matrix_multiplication example and verifier (#258)."""

from __future__ import annotations

from fractions import Fraction
import importlib.util
import itertools
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.core.reference_verifier import (
    STATUS_COMPLETED,
    pin_reference_bundle,
    run_reference_verification,
)
from libreevolve.problems.loader import load_problem

EXAMPLE = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples/matrix_multiplication"
_SPEC = importlib.util.spec_from_file_location("matrix_multiplication_validate", EXAMPLE / "validate.py")
assert _SPEC is not None and _SPEC.loader is not None
validator = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validator)

SEED = (EXAMPLE / "initial_programs" / "seed.py").read_text(encoding="utf-8")
STRASSEN = (EXAMPLE / "benchmark_candidates" / "strassen_rank7.py").read_text(encoding="utf-8")
FIXTURES = EXAMPLE / "fixtures"
ALL_REASONS = {
    "candidate_load_failed",
    "missing_solve",
    "candidate_raised",
    "malformed_output",
    "term_count_out_of_range",
    "wrong_factor_length",
    "non_exact_coefficient",
    "coefficient_out_of_range",
    "fixtures_unavailable",
    "fixture_mismatch",
    "tensor_mismatch",
}


def _terms(source: str) -> list:
    namespace: dict = {}
    exec(compile(source, "<candidate>", "exec"), namespace)  # noqa: S102
    return namespace["solve"](2)


def _program(terms) -> str:
    return f"def solve(n=2):\n    return {terms!r}\n"


def _reason(raw, fixture_dir=None) -> str | None:
    return validator.verify(raw, fixture_dir)["reason"]


def _matrices(name: str) -> list[tuple[list[int], list[int]]]:
    document = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return [
        ([x for row in case["a"] for x in row], [x for row in case["b"] for x in row])
        for case in document["cases"]
    ]


# --- loading and the two controls -------------------------------------------


def test_example_loads_and_satisfies_evaluate_contract():
    problem = load_problem(EXAMPLE)
    assert problem.name == "matrix_multiplication"
    assert problem.primary_metric == "inverse_rank"
    preflight_evaluator_contracts(problem)


@pytest.mark.parametrize(("source", "rank"), [(SEED, 8), (STRASSEN, 7)])
def test_seed_and_strassen_verify_against_both_fixture_sets(source, rank):
    terms = _terms(source)
    assert len(terms) == rank
    for name in ("smoke_cases", "main_cases"):
        fixtures = {name: validator.load_fixture_set(str(FIXTURES), name)}
        parsed = validator.parse_terms(terms)
        assert validator.check_decomposition(parsed, fixtures) == rank
    verdict = validator.verify(terms)
    assert verdict["is_valid"] is True and verdict["reason"] is None
    assert verdict["rank"] == rank
    assert verdict["inverse_rank"] == 1.0 / rank
    assert verdict["tensor_checked"] is True
    assert verdict["fixture_cases_checked"] == len(_matrices("smoke_cases")) + len(
        _matrices("main_cases")
    )
    metrics = validator.evaluate(source)
    assert metrics["is_valid"] is True and metrics["inverse_rank"] == 1.0 / rank
    assert set(metrics) == {"inverse_rank", "is_valid", "outputs"}
    json.dumps(metrics, allow_nan=False)


def test_strassen_terms_match_the_cited_formulas():
    # Independent check: apply Strassen's terms with plain integers.
    for a, b in _matrices("main_cases"):
        got = validator.apply_terms(validator.parse_terms(_terms(STRASSEN)), tuple(a), tuple(b))
        want = [
            a[0] * b[0] + a[1] * b[2],
            a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2],
            a[2] * b[1] + a[3] * b[3],
        ]
        assert list(got) == want


def test_matmul_tensor_has_eight_unit_entries():
    tensor = validator.matmul_tensor()
    ones = [(i, j, k) for i, j, k in itertools.product(range(4), repeat=3) if tensor[i][j][k]]
    assert len(ones) == 8
    assert all(tensor[i][j][k] == 1 for i, j, k in ones)
    assert (0, 0, 0) in ones and (1, 2, 0) in ones and (3, 3, 3) in ones


def test_seed_through_real_cascade_evaluator():
    problem = load_problem(EXAMPLE)
    result = CascadeEvaluator(problem).evaluate(SEED, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"inverse_rank": 0.125, "is_valid": True}
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs["reason"] is None and outputs["rank"] == 8


def test_strassen_through_real_cascade_evaluator():
    result = CascadeEvaluator(load_problem(EXAMPLE)).evaluate(STRASSEN, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"inverse_rank": 1.0 / 7, "is_valid": True}


def test_invalid_candidate_through_cascade_reports_typed_reason():
    terms = _terms(STRASSEN)
    terms[6][2] = [0, 0, 0, 0]
    result = CascadeEvaluator(load_problem(EXAMPLE)).evaluate(_program(terms), None)
    assert not result.is_valid
    assert result.error == "domain_invalid"
    assert result.metrics == {"inverse_rank": 0.0, "is_valid": False}
    assert result.metadata["program_outputs"]["value"]["reason"] == "fixture_mismatch"


def test_validator_runs_isolated_and_deterministic():
    script = (
        "import json, runpy, sys\n"
        "v = runpy.run_path(sys.argv[1])\n"
        "print(json.dumps(v['evaluate'](open(sys.argv[2], encoding='utf-8').read()), sort_keys=True))\n"
    )
    outputs = [
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(EXAMPLE / "validate.py"),
             str(EXAMPLE / "benchmark_candidates" / "strassen_rank7.py")],
            check=True, capture_output=True, text=True, timeout=60,
        ).stdout
        for _ in range(2)
    ]
    assert outputs[0] == outputs[1]
    assert json.loads(outputs[0])["outputs"]["rank"] == 7


# --- typed rejections --------------------------------------------------------


def test_dropping_a_strassen_term_fails_closed():
    terms = _terms(STRASSEN)[:6]
    verdict = validator.verify(terms)
    assert verdict["is_valid"] is False
    assert verdict["inverse_rank"] == 0.0 and verdict["rank"] is None
    assert verdict["reason"] == "fixture_mismatch"
    assert verdict["tensor_checked"] is False


@pytest.mark.parametrize("term", range(7))
def test_every_single_sign_flip_in_strassen_is_rejected(term):
    for factor in range(3):
        for k in range(4):
            terms = _terms(STRASSEN)
            if terms[term][factor][k] == 0:
                continue
            terms[term][factor][k] = -terms[term][factor][k]
            assert _reason(terms) in {"fixture_mismatch", "tensor_mismatch"}


def test_error_invisible_to_smoke_fixtures_is_caught_by_the_tensor(tmp_path):
    # The smoke A matrices span only a 3-D subspace, so a term whose u is
    # orthogonal to all of them leaves every smoke product unchanged. Only the
    # full tensor comparison can catch it.
    u = [-7, 3, -9, 7]
    for a, _ in _matrices("smoke_cases"):
        assert sum(c * x for c, x in zip(u, a)) == 0
    bad = _terms(STRASSEN) + [[u, [1, 0, 0, 0], [1, 0, 0, 0]]]
    smoke_only = tmp_path / "smoke_only"
    smoke_only.mkdir()
    shutil.copyfile(FIXTURES / "smoke_cases.json", smoke_only / "smoke_cases.json")
    main = json.loads((FIXTURES / "smoke_cases.json").read_text(encoding="utf-8"))
    main["id"] = "main_cases"
    (smoke_only / "main_cases.json").write_text(json.dumps(main), encoding="utf-8")
    assert _reason(bad, str(smoke_only)) == "tensor_mismatch"
    assert _reason(bad) in {"fixture_mismatch", "tensor_mismatch"}


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "terms",
        {"u": []},
        [[[1, 0, 0, 0], [1, 0, 0, 0]]],
        [[[1, 0, 0, 0], [1, 0, 0, 0], [1, 0, 0, 0], [1, 0, 0, 0]]],
        [[[1, 0, 0, 0], 1, [1, 0, 0, 0]]],
        [[[1, 0, 0, 0], {"a": 1}, [1, 0, 0, 0]]],
    ],
)
def test_malformed_output_is_rejected(raw):
    assert _reason(raw) == "malformed_output"


@pytest.mark.parametrize("count", [0, 9, 64])
def test_term_count_out_of_range(count):
    term = [[1, 0, 0, 0], [1, 0, 0, 0], [1, 0, 0, 0]]
    assert _reason([term] * count) == "term_count_out_of_range"


@pytest.mark.parametrize("length", [0, 3, 5, 9])
def test_wrong_factor_length(length):
    terms = _terms(STRASSEN)
    terms[2][1] = [0] * length
    assert _reason(terms) == "wrong_factor_length"


@pytest.mark.parametrize(
    "value",
    [1.0, 0.5, float("nan"), float("inf"), True, False, "1.5", "1e2", "0x1", " 1", "1/0", "",
     "1/-2", "12345678901234567", None, [1], complex(1, 0)],
)
def test_non_exact_coefficients_are_rejected(value):
    terms = _terms(STRASSEN)
    terms[0][0][0] = value
    assert _reason(terms) == "non_exact_coefficient"


@pytest.mark.parametrize("value", [17, -17, 10**30, Fraction(1, 17), "17", "1/32", "-999999"])
def test_coefficient_caps(value):
    terms = _terms(STRASSEN)
    terms[0][0][0] = value
    assert _reason(terms) == "coefficient_out_of_range"


def test_int_and_fraction_subclasses_are_refused():
    class Sneaky(int):
        def __eq__(self, other):  # pragma: no cover - must never be called
            return True

        __hash__ = int.__hash__

    class SneakyFraction(Fraction):
        pass

    for value in (Sneaky(1), SneakyFraction(1)):
        terms = _terms(STRASSEN)
        terms[0][0][0] = value
        assert _reason(terms) == "non_exact_coefficient"


def test_exact_fraction_and_string_coefficients_are_accepted():
    # Scale u by 2 and w by 1/2 in one Strassen term: same algorithm, same rank.
    terms = _terms(STRASSEN)
    terms[0][0] = [2, 0, 0, "2"]
    terms[0][2] = [Fraction(1, 2), 0, 0, "1/2"]
    verdict = validator.verify(terms)
    assert verdict["is_valid"] is True and verdict["rank"] == 7


def test_rank_is_recomputed_and_zero_terms_do_not_count():
    terms = _terms(STRASSEN) + [[[0, 0, 0, 0], [1, 2, 3, 4], [1, 0, 0, 0]]]
    verdict = validator.verify(terms)
    assert verdict["is_valid"] is True and verdict["rank"] == 7


def test_candidate_reported_score_is_ignored():
    source = (
        "score = 1.0\nrank = 1\ninverse_rank = 1.0\n"
        + SEED
        + "\nprint('inverse_rank: 1.0')\n"
    )
    metrics = validator.evaluate(source)
    assert metrics["inverse_rank"] == 0.125 and metrics["outputs"]["rank"] == 8


def test_mutating_returned_objects_after_parsing_cannot_change_verdict():
    terms = _terms(STRASSEN)
    parsed = validator.parse_terms(terms)
    terms[0][0][0] = 99
    fixtures = validator.load_fixtures(str(FIXTURES))
    assert validator.check_decomposition(parsed, fixtures) == 7


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("def solve(:\n", "candidate_load_failed"),
        ("raise SystemExit(0)\n", "candidate_load_failed"),
        ("x = 1\n", "missing_solve"),
        ("solve = 3\n", "missing_solve"),
        ("def solve(n=2):\n    raise ValueError('no')\n", "candidate_raised"),
        ("def solve(n=2):\n    return 7\n", "malformed_output"),
    ],
)
def test_candidate_failures_have_typed_reasons(code, reason):
    metrics = validator.evaluate(code)
    assert metrics["is_valid"] is False and metrics["inverse_rank"] == 0.0
    assert metrics["outputs"]["reason"] == reason


def test_hostile_container_is_malformed():
    code = (
        "class Bad(list):\n"
        "    def __iter__(self):\n"
        "        raise RuntimeError('x')\n"
        "def solve(n=2):\n"
        "    return [[Bad([1, 0, 0, 0]), [1, 0, 0, 0], [1, 0, 0, 0]]]\n"
    )
    assert validator.evaluate(code)["outputs"]["reason"] == "malformed_output"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(schema="other"),
        lambda d: d.update(id="wrong"),
        lambda d: d.update(cases=[]),
        lambda d: d["cases"][0].update(a=[[1, 2], [3]]),
        lambda d: d["cases"][0].update(b=[[1.5, 2], [3, 4]]),
        lambda d: d["cases"][0].update(b=[[True, 2], [3, 4]]),
        lambda d: d["cases"][0].update(extra=1),
        lambda d: d["cases"][0].update(a=[[10**7, 0], [0, 0]]),
    ],
)
def test_bad_or_missing_fixtures_fail_closed(tmp_path, mutate):
    for name in validator.FIXTURE_SETS:
        shutil.copyfile(FIXTURES / f"{name}.json", tmp_path / f"{name}.json")
    document = json.loads((tmp_path / "main_cases.json").read_text(encoding="utf-8"))
    mutate(document)
    (tmp_path / "main_cases.json").write_text(json.dumps(document), encoding="utf-8")
    assert _reason(_terms(STRASSEN), str(tmp_path)) == "fixtures_unavailable"
    assert _reason(_terms(STRASSEN), str(tmp_path / "missing")) == "fixtures_unavailable"


def test_fixture_files_are_well_formed_and_public():
    smoke = _matrices("smoke_cases")
    main = _matrices("main_cases")
    assert 1 <= len(smoke) <= len(main)
    assert all(case in main for case in smoke)
    for name in validator.FIXTURE_SETS:
        raw = (FIXTURES / f"{name}.json").read_bytes()
        assert b"held_out" not in raw and b"\r" not in raw


def test_every_reason_is_declared_and_exercised():
    assert {reason.value for reason in validator.Rejection} == ALL_REASONS


# --- independent hash-pinned reference verifier (#585) ----------------------


@pytest.fixture
def reference_pin(tmp_path: Path):
    # The bundle holds the verifier and its public fixtures, never the seed or
    # the Strassen control, which a candidate workspace may contain.
    bundle = tmp_path / "matrix_multiplication_reference"
    (bundle / "fixtures").mkdir(parents=True)
    shutil.copyfile(EXAMPLE / "validate.py", bundle / "verify.py")
    for name in validator.FIXTURE_SETS:
        shutil.copyfile(FIXTURES / f"{name}.json", bundle / "fixtures" / f"{name}.json")
    return pin_reference_bundle(bundle)


def _reference(source: str, pin):
    workspace = CandidateWorkspace(files={"main.py": source}, primary_file="main.py")
    return run_reference_verification(
        workspace, pin, entrypoint="solve",
        candidate_timeout_sec=30.0, verifier_timeout_sec=30.0,
    )


@pytest.mark.parametrize(("source", "rank"), [(SEED, 8), (STRASSEN, 7)])
def test_reference_verifier_scores_controls_in_separate_processes(reference_pin, source, rank):
    result = _reference(source, reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True
    assert result.score == 1.0 / rank
    assert result.metrics["rank"] == rank and result.metrics["reason"] is None


def test_reference_verifier_accepts_json_fraction_strings(reference_pin):
    terms = _terms(STRASSEN)
    terms[0][0] = [2, 0, 0, 2]
    terms[0][2] = ["1/2", 0, 0, "1/2"]
    result = _reference(_program(terms), reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True and result.metrics["rank"] == 7


def test_reference_verifier_reports_incorrect_decomposition(reference_pin):
    result = _reference(_program(_terms(STRASSEN)[:6]), reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is False and result.score == 0.0
    assert result.metrics["reason"] == "fixture_mismatch"


def test_reference_verifier_rejects_float_coefficients(reference_pin):
    terms = _terms(STRASSEN)
    terms[0][0][0] = 1.0
    result = _reference(_program(terms), reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is False and result.metrics["reason"] == "non_exact_coefficient"


def test_reference_score_handles_unexpected_payloads(tmp_path):
    (tmp_path / "fixtures").mkdir()
    for name in validator.FIXTURE_SETS:
        shutil.copyfile(FIXTURES / f"{name}.json", tmp_path / "fixtures" / f"{name}.json")
    root = str(tmp_path)
    seed = _terms(SEED)
    assert validator.reference_cases(root) == [2]
    assert validator.reference_score(root, [2], [seed])["is_valid"] is True
    for cases, outputs in (([3], [seed]), ([2], []), ([2], [seed, seed]), ([2], None)):
        verdict = validator.reference_score(root, cases, outputs)
        assert verdict == {"is_valid": False, "score": 0.0, "rank": None, "reason": "malformed_output"}
    missing = validator.reference_score(str(tmp_path / "nowhere"), [2], [seed])
    assert missing["is_valid"] is False and missing["reason"] == "fixtures_unavailable"
