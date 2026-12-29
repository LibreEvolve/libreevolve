"""Offline end-to-end checks for the two bundled TCS construction controls."""

import hashlib
import json
from pathlib import Path
import shutil

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.cli_benchmarks import (
    BenchmarkVerdict,
    build_reference_bundle,
    get_benchmark,
    offline_preflight,
    problem_source,
    scaffold_problem,
    seed_workspace,
    verify_benchmark,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.core.loop import _evaluation_cache_contract_sha256
from libreevolve.problems import bundled_verifiers
from libreevolve.problems.loader import load_problem


@pytest.mark.parametrize("name", ["tcs_ramanujan", "tcs_max_k_cut"])
def test_cli_accepts_untouched_scaffold_directory(tmp_path: Path, name: str) -> None:
    runner = CliRunner()
    scaffold = tmp_path / "task"
    init = runner.invoke(cli, ["init", "--problem", name, str(scaffold)])
    assert init.exit_code == 0, init.output

    primary = "initial_programs/seed.py"
    verified = runner.invoke(cli, [
        "benchmark", "verify", name, "--candidate", str(scaffold),
        "--primary-file", primary, "--json",
    ])
    assert verified.exit_code == 0, verified.output
    verdict = json.loads(verified.output)
    assert verdict["accepted"] is True
    assert verdict["reference_verification"]["execution"]["primary_file"] == primary


@pytest.mark.parametrize(
    ("name", "helper"),
    [("tcs_ramanujan", "ramanujan_verifier.py"), ("tcs_max_k_cut", "gadget_verifier.py")],
)
def test_scoring_helper_is_captured_for_bundled_and_scaffolded_runs(
    tmp_path: Path, name: str, helper: str,
) -> None:
    source = problem_source(name)
    scaffold = tmp_path / name  # The directory name alone must not select a bundled helper.
    scaffold_problem(name, scaffold)
    expected = hashlib.sha256((scaffold / helper).read_bytes()).hexdigest()

    [bundled] = preflight_evaluator_contracts(load_problem(source))
    assert bundled["bundled_verifier_source"]["path"] == helper
    assert bundled["bundled_verifier_source"]["sha256"] == expected

    [local] = preflight_evaluator_contracts(load_problem(scaffold))
    assert "bundled_verifier_source" not in local
    companions = {item["path"]: item["sha256"] for item in local["companion_sources"]["files"]}
    assert companions[helper] == expected


def test_bundled_helper_only_revision_changes_cache_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Use a private copy of the package layout; never edit installed sources.
    name = "tcs_ramanujan"
    source = problem_source(name)
    example = shutil.copytree(source, tmp_path / "examples" / name)
    helper = Path("benchmarks/tcs_hardness/ramanujan_verifier.py")
    target = tmp_path / helper
    target.parent.mkdir(parents=True)
    shutil.copyfile(source.parents[1] / helper, target)
    monkeypatch.setattr(bundled_verifiers, "_PROBLEMS_ROOT", tmp_path)
    problem = load_problem(example)
    config = Config()
    before = preflight_evaluator_contracts(problem)
    target.write_bytes(target.read_bytes() + b"\n# revised verifier\n")
    after = preflight_evaluator_contracts(problem)
    assert before[0]["sha256"] == after[0]["sha256"]
    assert _evaluation_cache_contract_sha256(problem, config, before) != (
        _evaluation_cache_contract_sha256(problem, config, after)
    )


@pytest.mark.parametrize(
    ("name", "helper", "score"),
    [
        ("tcs_ramanujan", "ramanujan_verifier.py", 1.0),
        ("tcs_max_k_cut", "gadget_verifier.py", 0.2),
    ],
)
def test_scaffold_preflight_and_verify_public_seed(
    tmp_path: Path, name: str, helper: str, score: float,
) -> None:
    source = problem_source(name)
    problem = load_problem(source)
    assert len(problem.initial_programs) == 1
    assert offline_preflight(source).evaluator_contracts >= 1

    scaffold = tmp_path / "task"
    report = scaffold_problem(name, scaffold)
    assert report.seed_count == 1
    assert (scaffold / helper).is_file()
    spec = get_benchmark(name)
    pin = build_reference_bundle(spec, tmp_path / "bundle")
    assert set(pin.file_map()) == {"verify.py", helper}
    assert (pin.root / helper).read_bytes() == (scaffold / helper).read_bytes()

    for problem in (problem, load_problem(scaffold)):
        training = CascadeEvaluator(problem).evaluate(problem.initial_programs[0], None)
        assert training.is_valid, training.stderr
        assert training.metrics["score"] == pytest.approx(score)

    result = verify_benchmark(spec, seed_workspace(spec))
    assert BenchmarkVerdict(spec, result).accepted, result.detail
    assert result.reference_digest == pin.digest
    assert result.case_count == 2
    assert result.score == pytest.approx(score)
    details = result.metrics["outputs"]
    if name == "tcs_ramanujan":
        assert details["spectral_gap_lower_bounds"][0] == "1"
        assert len(details["spectral_gap_lower_bounds"]) == 2
    else:
        assert [case["gap"] for case in details["gaps"]] == ["1", "1"]
        assert [case["completeness"] for case in details["gaps"]] == ["3", "5"]
        assert [case["soundness"] for case in details["gaps"]] == ["2", "4"]


@pytest.mark.parametrize(
    ("name", "suffix", "reason"),
    [
        (
            "tcs_ramanujan",
            "\nseed = solve\ndef solve(n):\n    edges = seed(n)\n"
            "    if n == 14: edges[0][0] = 4\n    return edges\n",
            "n=14: graph is not regular",
        ),
        (
            "tcs_max_k_cut",
            "\nseed = solve\ndef solve(aux):\n    return seed(aux) if aux == 2 else [[2, 3, 1]]\n",
            "auxiliary=4: no gap",
        ),
        (
            "tcs_max_k_cut",
            "\nseed = solve\ndef solve(aux):\n    return seed(aux) if aux == 2 else [[0, 1, 0.5]]\n",
            "auxiliary=4: expected bounded integer or rational edge rows",
        ),
    ],
)
def test_rejects_invalid_second_case(name: str, suffix: str, reason: str) -> None:
    problem = load_problem(problem_source(name))
    code = problem.initial_programs[0] + suffix
    training = CascadeEvaluator(problem).evaluate(code, None)
    assert not training.is_valid
    assert training.error == "domain_invalid"

    spec = get_benchmark(name)
    result = verify_benchmark(spec, CandidateWorkspace.from_code(code))
    assert result.status == "completed", result.detail
    assert not BenchmarkVerdict(spec, result).accepted
    assert result.is_valid is False
    assert result.score == 0.0
    assert result.metrics["outputs"]["reason"].startswith(reason)


def test_rational_weights_are_exact_and_uniform_rescaling_preserves_score() -> None:
    name = "tcs_max_k_cut"
    problem = load_problem(problem_source(name))
    code = problem.initial_programs[0] + (
        "\nseed = solve\ndef solve(aux):\n    return tuple((u, v, '3/7') for u, v in seed(aux))\n"
    )
    training = CascadeEvaluator(problem).evaluate(code, None)
    assert training.is_valid, training.stderr
    assert training.metrics["score"] == pytest.approx(0.2)

    spec = get_benchmark(name)
    result = verify_benchmark(spec, CandidateWorkspace.from_code(code))
    assert BenchmarkVerdict(spec, result).accepted, result.detail
    assert result.score == pytest.approx(0.2)
    assert result.metrics["outputs"]["gaps"] == [
        {"auxiliary": 2, "completeness": "9/7", "soundness": "6/7", "gap": "3/7", "relative_gap": "1/3"},
        {"auxiliary": 4, "completeness": "15/7", "soundness": "12/7", "gap": "3/7", "relative_gap": "1/5"},
    ]
