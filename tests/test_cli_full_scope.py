"""Offline tests for the full-scope CLI (#285): init, doctor, resume, benchmark, ablate.

Every test blocks socket creation and makes no provider call. Reference
verification runs local subprocesses only (not a security sandbox).
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import shutil
import socket

from click.testing import CliRunner
import pytest
import yaml

from libreevolve import cli_benchmarks as bench
from libreevolve.cli import EXIT_VERIFICATION_FAILED, cli

INIT_PROBLEMS = ("circle_packing", "matrix_multiplication", "sorting", "workspace_math")
LOOPBACK = "http://127.0.0.1:11434"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network access is forbidden in offline CLI tests")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture(autouse=True)
def _no_provider_calls(monkeypatch):
    import libreevolve.alpha as alpha_mod
    import libreevolve.llm.ensemble as ensemble

    def no_login(*args, **kwargs):
        raise AssertionError("credential/client check must not run offline")

    def no_llm(*args, **kwargs):
        raise AssertionError("no LLM client may be built")

    monkeypatch.setattr(alpha_mod, "_codex_login_status", no_login)
    monkeypatch.setattr(ensemble, "build_llm", no_llm)


def _invoke(*args: str):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


# ------------------------------------------------------- backward compatibility


@pytest.mark.parametrize(
    "command",
    [["alpha", "--help"], ["alpha", "init", "--help"], ["alpha", "doctor", "--help"],
     ["alpha", "report", "--help"], ["alpha", "export", "--help"],
     ["run", "--help"], ["show", "--help"]],
)
def test_existing_commands_are_preserved(command):
    result = _invoke(*command)
    assert result.exit_code == 0, result.output


def test_alpha_init_and_alpha_doctor_still_work(tmp_path):
    dest = tmp_path / "bp"
    assert _invoke("alpha", "init", str(dest)).exit_code == 0
    result = _invoke("alpha", "doctor", str(dest), "--offline")
    assert result.exit_code == 0, result.output
    assert "Credential checks: skipped (offline)" in result.output


def test_top_level_help_lists_new_commands():
    output = _invoke("--help").output
    for name in ("init", "doctor", "resume", "benchmark", "ablate", "problems", "alpha", "run"):
        assert name in output


# ---------------------------------------------------------------------- init


def test_registered_problems_cover_required_examples():
    names = bench.registered_problems()
    for name in INIT_PROBLEMS:
        assert name in names
    assert _invoke("problems").output.split() == list(names)


@pytest.mark.parametrize("problem", INIT_PROBLEMS)
def test_init_scaffolds_registered_problem_with_offline_preflight(tmp_path, problem):
    dest = tmp_path / problem
    result = _invoke("init", "--problem", problem, str(dest))
    assert result.exit_code == 0, result.output
    assert "Offline preflight: passed" in result.output
    assert "no provider call" in result.output
    assert (dest / "validate.py").is_file()
    assert (dest / "initial_programs").is_dir()
    assert not list(dest.rglob("__pycache__"))
    config = yaml.safe_load((dest / "config.yaml").read_text(encoding="utf-8"))
    assert config["backends"][0]["type"] == "codex"
    for limit in ("max_evaluations", "max_runtime_seconds", "max_llm_calls"):
        assert isinstance(config[limit], int | float) and config[limit] > 0
    # The Codex working directory sits beside, not inside, the evaluator files.
    assert (dest / ".codex-alpha-workspace").is_dir()
    # The scaffold passes the same preflight again and loads as a problem.
    report = bench.offline_preflight(dest)
    assert report.seed_count >= 1 and report.evaluator_contracts >= 1


def test_init_keeps_a_bundled_config(tmp_path):
    dest = tmp_path / "sn9"
    result = _invoke("init", "--problem", "sorting_network_9", str(dest))
    assert result.exit_code == 0, result.output
    assert "config.yaml: kept from the bundled problem." in result.output
    source = bench.problem_source("sorting_network_9") / "config.yaml"
    assert (dest / "config.yaml").read_bytes() == source.read_bytes()


def test_init_refuses_existing_destination(tmp_path):
    dest = tmp_path / "taken"
    dest.mkdir()
    (dest / "keep.txt").write_text("mine", encoding="utf-8")
    result = _invoke("init", "--problem", "sorting", str(dest))
    assert result.exit_code != 0
    assert "already exists" in result.output
    assert sorted(p.name for p in dest.iterdir()) == ["keep.txt"]


def test_init_refuses_unknown_problem(tmp_path):
    dest = tmp_path / "x"
    result = _invoke("init", "--problem", "not_a_problem", str(dest))
    assert result.exit_code != 0
    assert "unknown problem" in result.output
    assert not dest.exists()


def test_init_removes_scaffold_when_preflight_fails(tmp_path, monkeypatch):
    def broken(problem_dir):
        raise ValueError("evaluator contract broken")

    monkeypatch.setattr(bench, "offline_preflight", broken)
    dest = tmp_path / "broken"
    result = _invoke("init", "--problem", "circle_packing", str(dest))
    assert result.exit_code != 0
    assert "evaluator contract broken" in result.output
    assert not dest.exists()


# -------------------------------------------------------------------- doctor


def _ollama_task(tmp_path: Path) -> Path:
    dest = tmp_path / "ollama_task"
    assert _invoke("init", "--problem", "sorting", str(dest)).exit_code == 0
    config_path = dest / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["backends"] = [{"type": "ollama", "model": "fake-small", "host": LOOPBACK}]
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return dest


def test_doctor_offline_passes_on_scaffold_without_provider_calls(tmp_path):
    dest = tmp_path / "cp"
    assert _invoke("init", "--problem", "circle_packing", str(dest)).exit_code == 0
    result = _invoke("doctor", str(dest), "--offline")
    assert result.exit_code == 0, result.output
    assert "Task and evaluator contract: passed" in result.output
    assert "Credential checks: skipped (offline)" in result.output


@pytest.mark.parametrize("kind", ["codex", "ollama"])
def test_doctor_runs_the_shared_alpha_doctor_logic(tmp_path, kind):
    """The top-level doctor delegates to `alpha doctor`; it never diverges.

    Whatever backends `alpha doctor` accepts (#615 widens it to every
    registered provider), the top-level command gives the same verdict.
    """
    if kind == "codex":
        dest = tmp_path / "codex_task"
        assert _invoke("init", "--problem", "matrix_multiplication", str(dest)).exit_code == 0
    else:
        dest = _ollama_task(tmp_path)
    top = CliRunner().invoke(cli, ["doctor", str(dest), "--offline"])
    shared = CliRunner().invoke(cli, ["alpha", "doctor", str(dest), "--offline"])
    assert top.exit_code == shared.exit_code
    assert top.output == shared.output


def test_doctor_reports_broken_problem(tmp_path):
    dest = tmp_path / "bad"
    assert _invoke("init", "--problem", "sorting", str(dest)).exit_code == 0
    (dest / "validate.py").unlink()
    result = _invoke("doctor", str(dest), "--offline")
    assert result.exit_code != 0


# -------------------------------------------------------------------- resume


def test_resume_requires_problem_and_run_name_and_touches_nothing(tmp_path):
    # #254 wired resume to evolve(resume_from=...); its offline behaviour is
    # covered in tests/test_cli.py. Without --problem/--run-name it is a usage
    # error that reads and writes nothing.
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text("{}", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in run_dir.iterdir()}
    result = CliRunner().invoke(cli, ["resume", str(run_dir)])
    assert result.exit_code == 2
    assert {p.name: p.read_bytes() for p in run_dir.iterdir()} == before
    missing = CliRunner().invoke(cli, ["resume", str(tmp_path / "absent")])
    assert missing.exit_code == 2
    assert not (tmp_path / "absent").exists()


# ----------------------------------------------------------------- benchmark


def test_benchmark_list_reports_every_benchmark():
    result = _invoke("benchmark", "list", "--json")
    assert result.exit_code == 0
    listed = json.loads(result.output)
    assert [item["name"] for item in listed] == list(bench.benchmark_names())
    for name in INIT_PROBLEMS:
        assert name in bench.benchmark_names()
    text = _invoke("benchmark", "list").output
    assert "sorting: entrypoint=sort_list" in text
    assert "Acceptance: valid and every reference case must be sorted correctly" in text
    for item in listed:
        assert item["quality_threshold"]["metric"] == "score"
    for spec in bench.BENCHMARKS:
        assert spec.problem in bench.registered_problems()


@pytest.mark.parametrize("name", INIT_PROBLEMS)
def test_benchmark_verify_scores_bundled_seed_with_receipt(name):
    result = _invoke("benchmark", "verify", name, "--json", "--timeout-sec", "60")
    assert result.exit_code == 0, result.output
    verdict = json.loads(result.output)
    assert verdict["schema"] == bench.BENCHMARK_VERDICT_SCHEMA
    assert verdict["accepted"] is True
    assert verdict["validity"]["passed"] is True
    assert verdict["quality"]["passed"] is True
    record = verdict["reference_verification"]
    assert record["schema"] == "libreevolve.reference_verification.v2"
    assert record["status"] == "completed"
    assert record["is_valid"] is True
    assert record["acceptance_usable"] is True
    assert record["execution"]["case_count"] >= 1
    assert record["execution"]["entrypoint"] == bench.get_benchmark(name).entrypoint
    assert verdict["quality"]["observed"] == record["score"]
    assert verdict["receipt_digest"] == record["receipt_digest"]
    assert len(record["receipt_digest"]) == 64
    assert record["boundary"] == "local_host_subprocesses_not_a_security_sandbox"


def test_benchmark_verify_human_output_has_receipt():
    result = _invoke("benchmark", "verify", "sorting")
    assert result.exit_code == 0, result.output
    assert "Status:         completed" in result.output
    assert "Validity:       passed" in result.output
    assert "Quality:        passed" in result.output
    assert "Accepted:       True" in result.output
    assert "Receipt digest: " in result.output
    assert "not a security sandbox" in result.output


def _sorting_candidate(tmp_path: Path, body: str) -> Path:
    candidate = tmp_path / "cand" / "main.py"
    candidate.parent.mkdir()
    candidate.write_text(f"def sort_list(lst):\n    {body}\n", encoding="utf-8")
    return candidate


def test_benchmark_verify_rejects_invalid_candidate(tmp_path):
    candidate = _sorting_candidate(tmp_path, "return None")
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "sorting", "--candidate", str(candidate), "--json"]
    )
    assert result.exit_code == EXIT_VERIFICATION_FAILED
    verdict = json.loads(result.output)
    assert verdict["accepted"] is False
    assert verdict["validity"]["passed"] is False
    assert verdict["reference_verification"]["is_valid"] is False


def test_benchmark_verify_rejects_valid_but_all_wrong_candidate(tmp_path):
    """Valid output with zero correct answers must not be accepted."""
    candidate = _sorting_candidate(tmp_path, "return list(lst) + [-1]")
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "sorting", "--candidate", str(candidate), "--json"]
    )
    assert result.exit_code == EXIT_VERIFICATION_FAILED, result.output
    verdict = json.loads(result.output)
    record = verdict["reference_verification"]
    # The verifier calls it valid (well-formed lists) and usable on validity...
    assert record["status"] == "completed"
    assert record["is_valid"] is True
    assert verdict["validity"]["passed"] is True
    # ...but no case is correct, so the quality gate refuses it.
    assert record["score"] == 0.0
    assert verdict["quality"] == {
        "passed": False, "metric": "score", "observed": 0.0, "min_score": 1.0,
        "inclusive": True, "rule": bench.get_benchmark("sorting").quality_rule,
    }
    assert verdict["accepted"] is False
    text = CliRunner().invoke(
        cli, ["benchmark", "verify", "sorting", "--candidate", str(candidate)]
    )
    assert text.exit_code == EXIT_VERIFICATION_FAILED
    assert "Validity:       passed" in text.output
    assert "Quality:        failed" in text.output
    assert "Accepted:       False" in text.output


def test_benchmark_verify_rejects_partially_correct_sort(tmp_path):
    candidate = _sorting_candidate(tmp_path, "return lst")
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "sorting", "--candidate", str(candidate), "--json"]
    )
    assert result.exit_code == EXIT_VERIFICATION_FAILED
    verdict = json.loads(result.output)
    assert verdict["validity"]["passed"] is True
    assert 0.0 < verdict["quality"]["observed"] < 1.0
    assert verdict["quality"]["passed"] is False


@pytest.mark.parametrize("spec", bench.BENCHMARKS, ids=lambda spec: spec.name)
def test_every_benchmark_declares_a_quality_threshold(spec):
    result = bench.ReferenceVerificationResult(
        status="completed", is_valid=True, score=0.0, reference_digest="r",
        candidate_digest="c", primary_file="main.py", entrypoint=spec.entrypoint,
        verifier_path="verify.py", verifier_sha256="v", case_count=1,
    )
    verdict = bench.BenchmarkVerdict(spec, result)
    # A zero score is never acceptable, whatever the verifier's validity says.
    assert verdict.validity_passed is True
    assert verdict.quality_passed is False and verdict.accepted is False
    nan = dataclasses.replace(result, score=float("nan"))
    assert bench.BenchmarkVerdict(spec, nan).quality_passed is False


def test_benchmark_spec_refuses_vacuous_thresholds():
    with pytest.raises(ValueError):
        bench.BenchmarkSpec("x", "sorting", "f", "d", min_score=0.0,
                            min_score_inclusive=True, quality_rule="r")
    with pytest.raises(ValueError):
        bench.BenchmarkSpec("x", "sorting", "f", "d", min_score=float("inf"),
                            min_score_inclusive=False, quality_rule="r")


def test_benchmark_verify_refuses_empty_cases(tmp_path):
    bundle = tmp_path / "empty_bundle"
    bundle.mkdir()
    (bundle / "verify.py").write_text(
        "def reference_cases(root):\n    return []\n\n"
        "def reference_score(root, cases, outputs):\n"
        "    return {'is_valid': True, 'score': 1.0}\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "sorting", "--reference-bundle", str(bundle), "--json"]
    )
    assert result.exit_code == EXIT_VERIFICATION_FAILED
    verdict = json.loads(result.output)
    record = verdict["reference_verification"]
    assert record["status"] == "rejected"
    assert record["reason"] == "reference_cases_empty"
    assert record["acceptance_usable"] is False
    assert verdict["validity"]["passed"] is False and verdict["accepted"] is False


def test_benchmark_verify_accepts_workspace_directory(tmp_path):
    source = bench.problem_source("workspace_math") / "initial_programs" / "baseline"
    candidate = tmp_path / "ws"
    shutil.copytree(source, candidate, ignore=shutil.ignore_patterns("__pycache__"))
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "workspace_math", "--candidate", str(candidate), "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["accepted"] is True


def test_benchmark_verify_refuses_reference_inside_candidate(tmp_path):
    candidate = tmp_path / "cand"
    candidate.mkdir()
    (candidate / "main.py").write_text("def sort_list(lst):\n    return sorted(lst)\n",
                                       encoding="utf-8")
    bundle = candidate / "ref"
    bundle.mkdir()
    shutil.copyfile(bench.problem_source("sorting") / "validate.py", bundle / "verify.py")
    result = CliRunner().invoke(
        cli,
        ["benchmark", "verify", "sorting", "--candidate", str(candidate / "main.py"),
         "--reference-bundle", str(bundle), "--json"],
    )
    assert result.exit_code == EXIT_VERIFICATION_FAILED
    assert json.loads(result.output)["validity"]["reason"] == "reference_inside_workspace"


def test_benchmark_verify_unknown_name():
    result = CliRunner().invoke(cli, ["benchmark", "verify", "nope"])
    assert result.exit_code != 0
    assert "unknown benchmark" in result.output


def test_candidate_directory_needs_primary_file(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(bench.CliProblemError, match="primary-file"):
        bench.candidate_workspace(tmp_path)
    workspace = bench.candidate_workspace(tmp_path, "a.py")
    assert workspace.primary_file == "a.py"


# -------------------------------------------------------------------- ablate


def _spec(tmp_path: Path, backends: list[dict]) -> Path:
    from libreevolve.tools import ablation_runner as ar

    path = tmp_path / "spec.json"
    path.write_text(json.dumps({
        "kind": ar.SPEC_KIND, "base_config": {"backends": backends},
        "seeds": [1, 2], "max_llm_calls": 2, "max_evaluations": 3,
        "arms": ["full", "no_evolution"],
    }), encoding="utf-8")
    return path


def test_ablate_plan_only_runs_nothing(tmp_path):
    spec = _spec(tmp_path, [{"type": "ollama", "model": "small-fake", "host": LOOPBACK}])
    problem = bench.problem_source("sorting")
    out = tmp_path / "out"
    result = _invoke("ablate", str(spec), "--problem", str(problem),
                     "--output-dir", str(out), "--plan-only")
    assert result.exit_code == 0, result.output
    plan = json.loads(result.output)
    assert [arm["name"] for arm in plan["arms"]] == ["full", "no_evolution"]
    assert not out.exists()


def test_ablate_refuses_non_local_provider(tmp_path):
    spec = _spec(tmp_path, [{"type": "ollama", "model": "m", "host": "http://203.0.113.5:11434"}])
    result = CliRunner().invoke(
        cli, ["ablate", str(spec), "--problem", str(bench.problem_source("sorting")),
              "--output-dir", str(tmp_path / "o"), "--plan-only"],
    )
    assert result.exit_code == 1
    assert "refused" in result.output


def test_ablate_is_a_thin_wrapper_over_the_runner(tmp_path, monkeypatch):
    from libreevolve.tools import ablation_runner as ar

    seen: list[list[str]] = []

    def fake_main(argv):
        seen.append(list(argv))
        return 0

    monkeypatch.setattr(ar, "main", fake_main)
    spec = _spec(tmp_path, [])
    problem = bench.problem_source("sorting")
    result = _invoke("ablate", str(spec), "--problem", str(problem),
                     "--output-dir", str(tmp_path / "o"))
    assert result.exit_code == 0
    assert seen == [[str(spec), "--problem", str(problem), "--output-dir", str(tmp_path / "o")]]
