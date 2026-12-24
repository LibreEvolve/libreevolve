"""Strict evolution requires an evaluator-valid, digest-pinned initial seed.

All runs are offline: the mutation LLM is a local fake and every evaluator is
a small local ``validate.py`` fixture.
"""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.loop import VALID_THRESHOLD, evolve
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    ConstructorRole,
    workspace_sha256,
)
from libreevolve.problems.loader import (
    SEED_VALIDATION_REPORT_SCHEMA,
    SeedPin,
    SeedValidation,
    SeedValidationCode,
    SeedValidationReport,
    SeedDigestError,
    SeedDigestFailure,
    classify_seed,
    load_problem,
    pin_seed_workspaces,
)

DIFF = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"

VALIDATE = (
    "def evaluate(code):\n"
    "    if 'RAISE' in code:\n"
    "        raise RuntimeError('seed fixture evaluator failure')\n"
    "    if 'NOMETRIC' in code:\n"
    "        return {'score': 0.5, 'is_valid': True}\n"
    "    valid = 'INVALID' not in code\n"
    "    score = 1.0 if 'x=2' in code else 0.25\n"
    "    return {'score': score, 'size': 3.0, 'is_valid': valid}\n"
)

METRICS = (
    "metrics:\n"
    "  - name: score\n"
    "    primary: true\n"
    "    bounds: [0.0, 1.0]\n"
    "  - name: size\n"
    "    direction: minimize\n"
    "    bounds: [0.0, 10.0]\n"
)

# Intentionally invalid seed fixtures and the one code each must produce.
INVALID_SEED_FIXTURES = {
    "INVALID = True\nx=1\n": SeedValidationCode.EVALUATOR_INVALID,
    "RAISE = True\nx=1\n": SeedValidationCode.EVALUATOR_ERROR,
    "NOMETRIC = True\nx=1\n": SeedValidationCode.MALFORMED_METRICS,
}


class _FakeLLM:
    def __init__(self, responses=(DIFF,)):
        self.responses = list(responses)
        self.response_index = 0
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self._lock = threading.Lock()
        self.namespace = "fake"

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        response = self.responses[min(self.response_index, len(self.responses) - 1)]
        self.response_index += 1
        with self._lock:
            sequence = len(self.call_history) + 1
            call = {
                "id": f"{self.namespace}:call:{sequence}",
                "sequence_id": sequence,
                "role": role,
                "backend_idx": 0,
                "status": "ok",
                "prompt_chars": len(prompt),
                "output_chars": len(response),
            }
            self.call_history.append(call)
            self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return response, 0

    def record_reward(self, idx, reward, call_id=None):
        return {
            "record_type": "reward",
            "call_id": call_id,
            "backend_idx": idx,
            "reward": reward,
            "reward_raw": reward,
            "rewarded": True,
        }


def _problem_dir(tmp_path: Path, *seeds: str) -> Path:
    problem_dir = tmp_path / "seed_problem"
    seed_dir = problem_dir / "initial_programs"
    seed_dir.mkdir(parents=True)
    (problem_dir / "task_description.txt").write_text("Improve x.\n", encoding="utf-8")
    (problem_dir / "metrics.yaml").write_text(METRICS, encoding="utf-8")
    (problem_dir / "validate.py").write_text(VALIDATE, encoding="utf-8")
    for index, code in enumerate(seeds):
        (seed_dir / f"seed_{index}.py").write_text(code, encoding="utf-8")
    return problem_dir


def _config(tmp_path: Path, name: str, **overrides) -> Config:
    values = {
        "max_generations": 1,
        "mutation_mode": "diff",
        "log_dir": str(tmp_path / "runs"),
        "problem_name": name,
        "initial_program_validity_policy": "alphaevolve_strict",
    }
    values.update(overrides)
    return Config(**values)


def _run(tmp_path: Path, problem, name: str, **overrides) -> tuple[_FakeLLM, list[dict], dict]:
    llm = _FakeLLM()
    with patch.object(loop_module, "build_llm", return_value=llm):
        evolve(problem, _config(tmp_path, name, **overrides))
    run_dir = tmp_path / "runs" / name
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    runtime = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]
    return llm, history, runtime


def _seed_rows(history: list[dict]) -> list[dict]:
    return [row for row in history if row["metadata"].get("candidate_type") == "seed"]


# -- typed codes --------------------------------------------------------------


def _pin(code: str = "x=1\n", index: int = 0) -> tuple[SeedPin, CandidateWorkspace]:
    workspace = CandidateWorkspace.from_code(code)
    return SeedPin.from_workspace(index, workspace), workspace


def _classify(**overrides) -> SeedValidation:
    pin, workspace = _pin()
    values = {
        "workspaces_after": (workspace,),
        "evaluation": {"is_valid": True, "error": None},
        "metrics": {"score": 0.5, "size": 1.0},
        "fitness": 0.5,
        "declared_metrics": ("score", "size"),
        "valid_threshold": VALID_THRESHOLD,
    }
    values.update(overrides)
    return classify_seed(pin, **values)


def test_valid_and_each_invalid_fixture_gets_a_distinct_typed_code():
    _, other = _pin("x=99\n")
    cases = {
        SeedValidationCode.VALID: _classify(),
        SeedValidationCode.WORKSPACE_MUTATED: _classify(workspaces_after=(other,)),
        SeedValidationCode.NOT_EVALUATED: _classify(workspaces_after=(), evaluation=None),
        SeedValidationCode.EVALUATOR_ERROR: _classify(
            evaluation={"is_valid": False, "error": "timeout"}
        ),
        SeedValidationCode.EVALUATOR_INVALID: _classify(
            evaluation={"is_valid": False, "error": "domain_invalid"}
        ),
        SeedValidationCode.MALFORMED_METRICS: _classify(
            evaluation={"is_valid": False, "error": "malformed_metrics"}
        ),
        SeedValidationCode.NON_FINITE_FITNESS: _classify(fitness=math.nan),
        SeedValidationCode.BELOW_VALID_THRESHOLD: _classify(fitness=-0.25),
        SeedValidationCode.MISSING_DECLARED_METRICS: _classify(metrics={"score": 0.5}),
    }
    for expected, validation in cases.items():
        assert isinstance(validation.code, SeedValidationCode)
        assert validation.code is expected
        assert validation.ok is (expected is SeedValidationCode.VALID)
    assert set(cases) == set(SeedValidationCode)
    assert len({code.value for code in cases}) == len(cases)


@pytest.mark.parametrize(
    "error",
    ["subprocess_error", "timeout", "materialization_error", "held_out_isolation_violation"],
)
def test_evaluator_failures_are_errors_not_invalid_verdicts(error):
    validation = _classify(evaluation={"is_valid": False, "error": error})
    assert validation.code is SeedValidationCode.EVALUATOR_ERROR


def test_valid_flag_without_error_is_required():
    validation = _classify(evaluation={"is_valid": None, "error": None})
    assert validation.code is SeedValidationCode.EVALUATOR_INVALID


def test_missing_metrics_names_the_absent_or_non_finite_metrics():
    absent = _classify(metrics={"score": 0.5})
    non_finite = _classify(metrics={"score": 0.5, "size": math.inf})
    assert absent.missing_metrics == ("size",)
    assert non_finite.missing_metrics == ("size",)
    assert absent.to_record()["missing_metrics"] == ["size"]


def test_mutation_is_checked_before_any_evaluator_outcome():
    _, other = _pin("x=99\n")
    validation = _classify(
        workspaces_after=(other,), evaluation={"is_valid": False, "error": "boom"}
    )
    assert validation.code is SeedValidationCode.WORKSPACE_MUTATED
    assert validation.observed_sha256 == workspace_sha256(other)
    assert validation.observed_sha256 != validation.pinned_sha256


def test_evaluated_seed_needs_its_workspace():
    with pytest.raises(ValueError, match="workspace it was evaluated from"):
        _classify(workspaces_after=())


def test_seed_validation_rejects_inconsistent_missing_metrics():
    pin, _ = _pin()
    with pytest.raises(ValueError, match="missing metrics"):
        SeedValidation(0, SeedValidationCode.VALID, pin.sha256, pin.sha256, ("size",))
    with pytest.raises(ValueError, match="missing metrics"):
        SeedValidation(0, SeedValidationCode.MISSING_DECLARED_METRICS, pin.sha256)


# -- pins -------------------------------------------------------------------


def test_seed_pin_uses_artifact_identity_digest():
    pin, workspace = _pin()
    assert pin.identity == ArtifactIdentity.from_workspace(
        "seed-0", workspace, ConstructorRole.RAW
    )
    assert pin.sha256 == workspace_sha256(workspace)
    assert pin.matches(workspace)
    assert not pin.matches(CandidateWorkspace.from_code("x=2\n"))
    assert pin.to_record() == {"seed_index": 0, "workspace_sha256": pin.sha256}


def test_seed_pin_rejects_mismatched_identity():
    workspace = CandidateWorkspace.from_code("x=1\n")
    with pytest.raises(ValueError, match="name must match"):
        SeedPin(1, ArtifactIdentity.from_workspace("seed-0", workspace, ConstructorRole.RAW))
    with pytest.raises(ValueError, match="raw constructor role"):
        SeedPin(
            0, ArtifactIdentity.from_workspace("seed-0", workspace, ConstructorRole.SEARCH)
        )
    with pytest.raises(ValueError, match="nonnegative"):
        SeedPin.from_workspace(-1, workspace)


def test_pin_seed_workspaces_is_ordered():
    workspaces = [CandidateWorkspace.from_code("x=1\n"), CandidateWorkspace.from_code("x=3\n")]
    pins = pin_seed_workspaces(workspaces)
    assert [pin.index for pin in pins] == [0, 1]
    assert [pin.sha256 for pin in pins] == [workspace_sha256(w) for w in workspaces]
    with pytest.raises(ValueError, match="sequence"):
        pin_seed_workspaces("x=1\n")  # type: ignore[arg-type]


def test_load_problem_pins_seed_digests_at_load(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n", "x=3\n"))
    assert len(problem.seed_pins) == 2
    for pin, workspace in zip(problem.seed_pins, problem.initial_workspaces):
        assert pin.sha256 == workspace_sha256(workspace)



def _declare_digests(problem_dir: Path, digests: dict[str, str]) -> None:
    lines = ["seed_digests:"] + [f"  {name}: {digest}" for name, digest in digests.items()]
    (problem_dir / "initial_programs" / "seed_policy.yaml").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def test_declared_seed_digest_is_verified_against_the_load_time_pin(tmp_path):
    problem_dir = _problem_dir(tmp_path, "x=1\n")
    digest = workspace_sha256(CandidateWorkspace({"seed_0.py": "x=1\n"}, "seed_0.py"))
    _declare_digests(problem_dir, {"seed_0.py": digest})

    problem = load_problem(problem_dir)

    (pin,) = problem.seed_pins
    source = problem.initial_workspace_sources[0]
    assert pin.sha256 == digest
    assert source["seed_sha256"] == pin.sha256
    assert source["seed_digest_status"] == "verified"


def test_seed_bytes_are_hashed_once_for_pin_and_declared_digest(tmp_path):
    problem_dir = _problem_dir(tmp_path, "x=1\n", "x=3\n")
    digests = {
        f"seed_{index}.py": workspace_sha256(
            CandidateWorkspace({f"seed_{index}.py": code}, f"seed_{index}.py")
        )
        for index, code in enumerate(("x=1\n", "x=3\n"))
    }
    _declare_digests(problem_dir, digests)
    import libreevolve.problems.abstractions as abstractions

    real = abstractions.workspace_sha256
    calls: list[CandidateWorkspace] = []

    def counting(workspace: CandidateWorkspace) -> str:
        calls.append(workspace)
        return real(workspace)

    with patch.object(abstractions, "workspace_sha256", counting):
        problem = load_problem(problem_dir)

    assert len(calls) == len(problem.seed_pins) == 2
    assert [source["seed_digest_status"] for source in problem.initial_workspace_sources] == [
        "verified",
        "verified",
    ]


def test_declared_digest_mismatch_fails_at_load_before_strict_validation(tmp_path):
    problem_dir = _problem_dir(tmp_path, "x=1\n")
    wrong = workspace_sha256(CandidateWorkspace({"seed_0.py": "x=9\n"}, "seed_0.py"))
    _declare_digests(problem_dir, {"seed_0.py": wrong})

    with pytest.raises(SeedDigestError) as raised:
        load_problem(problem_dir)

    # A declared mismatch is #157's load-time error, not a SeedValidationCode:
    # no Problem exists, so no seed is evaluated and no model call can start.
    assert raised.value.code is SeedDigestFailure.MISMATCH
    assert raised.value.seed == "seed_0.py"
    assert not isinstance(raised.value.code, SeedValidationCode)


# -- report -------------------------------------------------------------------


def test_report_blocks_only_strict_evolution_with_an_invalid_seed():
    pin, workspace = _pin()
    valid = _classify()
    invalid = _classify(evaluation={"is_valid": False, "error": None})

    strict_ok = SeedValidationReport("alphaevolve_strict", (pin,), (valid,))
    strict_bad = SeedValidationReport("alphaevolve_strict", (pin,), (invalid,))
    permissive_bad = SeedValidationReport("permissive_baseline", (pin,), (invalid,))

    assert strict_ok.all_valid and not strict_ok.blocks_evolution
    assert strict_bad.blocks_evolution
    assert strict_bad.failure_codes == (SeedValidationCode.EVALUATOR_INVALID,)
    assert not permissive_bad.blocks_evolution
    record = strict_bad.to_record()
    assert record["schema"] == SEED_VALIDATION_REPORT_SCHEMA
    assert record["failure_codes"] == ["seed_evaluator_invalid"]
    assert record["pins"] == [pin.to_record()]
    assert record["seeds"][0]["code"] == "seed_evaluator_invalid"


def test_report_requires_one_validation_per_pin_with_matching_digest():
    pin, _ = _pin()
    other_pin, _ = _pin("x=5\n")
    with pytest.raises(ValueError, match="exactly one validation"):
        SeedValidationReport("alphaevolve_strict", (pin,), ())
    with pytest.raises(ValueError, match="digest must match"):
        SeedValidationReport("alphaevolve_strict", (other_pin,), (_classify(),))
    with pytest.raises(ValueError, match="policy"):
        SeedValidationReport("lenient", (pin,), (_classify(),))


def test_empty_strict_report_blocks_evolution():
    assert SeedValidationReport("alphaevolve_strict", (), ()).blocks_evolution


# -- evolve -------------------------------------------------------------------


def test_valid_seed_fixture_starts_strict_evolution(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n"))
    llm, history, runtime = _run(tmp_path, problem, "valid")

    (seed,) = _seed_rows(history)
    record = seed["metadata"]["seed_validation"]
    assert record["code"] == SeedValidationCode.VALID.value
    assert record["ok"] is True
    assert record["policy"] == "alphaevolve_strict"
    assert record["pinned_workspace_sha256"] == problem.seed_pins[0].sha256
    assert record["observed_workspace_sha256"] == problem.seed_pins[0].sha256
    assert llm.call_history, "a valid seed must let strict evolution call the model"
    assert runtime["stop_reason"] != "invalid_initial_programs"


@pytest.mark.parametrize(("code", "expected"), sorted(INVALID_SEED_FIXTURES.items()))
def test_invalid_seed_fixture_stops_strict_evolution_with_its_code(tmp_path, code, expected):
    problem = load_problem(_problem_dir(tmp_path, code))
    llm, history, runtime = _run(tmp_path, problem, "invalid")

    (seed,) = _seed_rows(history)
    assert seed["metadata"]["seed_validation"]["code"] == expected.value
    assert seed["metadata"]["seed_validation"]["ok"] is False
    assert runtime["stop_reason"] == "invalid_initial_programs"
    assert llm.call_history == [], "strict evolution must not mutate an invalid seed"


def test_one_invalid_seed_among_valid_seeds_stops_strict_evolution(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n", "INVALID = True\nx=1\n"))
    llm, history, runtime = _run(tmp_path, problem, "mixed")

    codes = [row["metadata"]["seed_validation"]["code"] for row in _seed_rows(history)]
    assert codes == ["seed_valid", "seed_evaluator_invalid"]
    assert runtime["stop_reason"] == "invalid_initial_programs"
    assert llm.call_history == []


def test_permissive_policy_is_the_explicit_override(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n", "INVALID = True\nx=1\n"))
    llm, history, runtime = _run(
        tmp_path,
        problem,
        "permissive",
        initial_program_validity_policy="permissive_baseline",
    )

    rows = _seed_rows(history)
    assert [row["metadata"]["seed_validation"]["code"] for row in rows] == [
        "seed_valid",
        "seed_evaluator_invalid",
    ]
    assert {row["metadata"]["seed_validation"]["policy"] for row in rows} == {
        "permissive_baseline"
    }
    assert runtime["stop_reason"] != "invalid_initial_programs"
    assert llm.call_history


def test_seed_edited_after_load_is_reported_as_mutated(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n"))
    pinned = problem.seed_pins[0].sha256
    workspace = problem.initial_workspaces[0]
    workspace.files[workspace.primary_file] = "x=1  # edited after load\n"

    llm, history, runtime = _run(tmp_path, problem, "edited")

    (seed,) = _seed_rows(history)
    record = seed["metadata"]["seed_validation"]
    assert record["code"] == SeedValidationCode.WORKSPACE_MUTATED.value
    assert record["pinned_workspace_sha256"] == pinned
    assert record["observed_workspace_sha256"] == workspace_sha256(workspace)
    assert runtime["stop_reason"] == "invalid_initial_programs"
    assert llm.call_history == []


def test_seed_pin_is_taken_before_the_evaluator_runs(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n"))
    original = CascadeEvaluator.evaluate

    def mutating_evaluate(self, workspace, *args, **kwargs):
        result = original(self, workspace, *args, **kwargs)
        workspace.files[workspace.primary_file] = "x=2\n"
        return result

    with patch.object(CascadeEvaluator, "evaluate", mutating_evaluate):
        llm, history, runtime = _run(tmp_path, problem, "evaluator_mutates")

    (seed,) = _seed_rows(history)
    assert seed["metadata"]["seed_validation"]["code"] == "seed_workspace_mutated"
    assert runtime["stop_reason"] == "invalid_initial_programs"
    assert llm.call_history == []


def test_seed_count_change_after_load_fails_closed(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n"))
    problem.initial_workspaces.append(CandidateWorkspace.from_code("x=3\n"))
    problem.initial_programs.append("x=3\n")
    with (
        patch.object(loop_module, "build_llm", return_value=_FakeLLM()),
        pytest.raises(ValueError, match="changed after load"),
    ):
        evolve(problem, _config(tmp_path, "count"))


def test_inline_problem_without_load_pins_is_pinned_at_run_start(tmp_path):
    loaded = load_problem(_problem_dir(tmp_path, "x=1\n"))
    loaded.seed_pins = ()
    loaded.initial_workspaces = []
    llm, history, runtime = _run(tmp_path, loaded, "inline")

    (seed,) = _seed_rows(history)
    record = seed["metadata"]["seed_validation"]
    assert record["code"] == "seed_valid"
    assert record["pinned_workspace_sha256"] == workspace_sha256(
        CandidateWorkspace.from_code("x=1\n")
    )
    assert llm.call_history
