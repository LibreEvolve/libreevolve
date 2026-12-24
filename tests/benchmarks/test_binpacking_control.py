"""Offline bin-packing vertical-slice control: seed vs evolved, held-out verifier.

The evolution here is driven by a scripted mutator patched in for
``build_llm``; no model request is made. Scores are a pipeline check, not
evidence of any published result.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import random
import threading
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.config import Config
from libreevolve.problems.benchmarks import binpacking_control as bc
from libreevolve.problems.loader import load_problem

EXAMPLE = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples/bin_packing"
SEED_CODE = (EXAMPLE / "initial_programs/seed.py").read_text(encoding="utf-8")

FIRST_FIT = '''def pack(items, capacity):
    bins, loads = [], []
    for item in items:
        for i, load in enumerate(loads):
            if load + item <= capacity:
                bins[i].append(item)
                loads[i] += item
                break
        else:
            bins.append([item])
            loads.append(item)
    return bins
'''
FIRST_FIT_DECREASING = FIRST_FIT.replace(
    "    bins, loads = [], []\n",
    "    items = sorted(items, reverse=True)\n    bins, loads = [], []\n",
    1,
)
OVERFLOW = "def pack(items, capacity):\n    return [items] if items else []\n"


def _fenced(code: str) -> str:
    return "```python\n" + code + "```"


SCRIPT = (_fenced(FIRST_FIT), _fenced(OVERFLOW), _fenced(FIRST_FIT_DECREASING))


class _ScriptedMutator:
    """Replays fixed responses through the LLM interface the loop expects."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self._lock = threading.Lock()
        self.namespace = "scripted"

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        with self._lock:
            index = len(self.prompts)
            self.prompts.append(prompt)
            response = self.responses[min(index, len(self.responses) - 1)]
            call = {
                "id": f"{self.namespace}:call:{index + 1}",
                "sequence_id": index + 1,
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


def _evolve(log_dir: Path, name: str) -> tuple[Path, _ScriptedMutator]:
    problem = load_problem(EXAMPLE)
    config = Config(max_generations=len(SCRIPT), log_dir=str(log_dir), problem_name=name, seed=7)
    mutator = _ScriptedMutator(SCRIPT)
    with patch.object(loop_module, "build_llm", return_value=mutator):
        loop_module.evolve(problem, config)
    return log_dir / name, mutator


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _example_validator():
    spec = importlib.util.spec_from_file_location("bp_control_validate", EXAMPLE / "validate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def evolved_run(tmp_path_factory):
    return _evolve(tmp_path_factory.mktemp("bp_control"), "vertical_slice")


# ------------------------------------------------------------- end-to-end


def test_scripted_evolution_admission_and_history(evolved_run):
    run_dir, mutator = evolved_run
    history = _rows(run_dir / "history.jsonl")
    events = {e["program_id"]: e for e in _rows(run_dir / "archive_events.jsonl")}

    assert len(mutator.prompts) == len(SCRIPT)
    assert [row["generation"] for row in history] == [0, 1, 2, 3]
    seed, first_fit, overflow, decreasing = history
    assert seed["metadata"]["candidate_type"] == "seed"
    assert seed["code"] == SEED_CODE
    ids = [row["id"] for row in history]
    for index, row in enumerate(history[1:], 1):
        assert row["parent_id"] in ids[:index]
        assert row["lineage"][-1] == row["parent_id"]

    for row in (seed, first_fit, decreasing):
        event = events[row["id"]]
        assert row["metrics"]["is_valid"] is True
        assert event["admitted"] is True and event["sampling_eligible"] is True
    assert seed["fitness"] < first_fit["fitness"] < decreasing["fitness"]

    rejected = events[overflow["id"]]
    assert overflow["metrics"]["is_valid"] is False
    assert rejected["admitted"] is False
    assert rejected["reason"] == "invalid_evaluation"
    assert rejected["sampling_eligible"] is False
    assert rejected["archive_sequence"] is None


def test_held_out_cases_never_reach_prompts(evolved_run):
    _, mutator = evolved_run
    family_cases = [c for c in bc.holdout_cases() if len(c.items) >= 21]
    for case in family_cases[:5]:
        needle = repr(list(case.items))[1:-1]
        assert all(needle not in prompt for prompt in mutator.prompts)
    assert all(bc.HOLDOUT_VERIFIER_ID not in prompt for prompt in mutator.prompts)


def test_control_scores_seed_and_evolved_on_holdout(evolved_run, tmp_path):
    run_dir, _ = evolved_run
    report = bc.run_binpacking_control(run_dir)
    record = report.to_record()

    assert record["schema"] == bc.BINPACKING_CONTROL_SCHEMA
    assert [c["role"] for c in record["candidates"]] == ["seed", "evolved", "evolved"]
    assert record["candidates"][0]["code_sha256"] == bc._sha256_text(SEED_CODE)
    assert len(report.evolved_results) >= 2
    assert all(result.holdout.valid for result in report.results)
    assert {r.holdout.case_count for r in report.results} == {len(bc.holdout_cases())}

    seed_quality = report.seed_result.holdout.quality
    evolved_quality = [r.holdout.quality for r in report.evolved_results]
    assert 0 < seed_quality < evolved_quality[0] < evolved_quality[1] <= 1
    comparison = record["comparison"]
    assert comparison["evolved_improving_on_seed"] == 2
    assert comparison["best_evolved_program_id"] == record["candidates"][2]["program_id"]
    assert comparison["best_evolved_delta_vs_seed"] == pytest.approx(
        evolved_quality[1] - seed_quality
    )

    assert [e["reason"] for e in record["excluded_evolved"]] == ["invalid_training_evaluation"]
    assert record["excluded_evolved"][0]["admission_reason"] == "invalid_evaluation"
    for candidate in record["candidates"]:
        assert candidate["training"]["admitted"] is True
        assert candidate["training"]["valid"] is True

    verifier = record["verifier"]
    assert verifier["id"] == bc.HOLDOUT_VERIFIER_ID
    assert verifier["cases_sha256"] == bc.holdout_cases_sha256(bc.holdout_cases())
    assert set(record["source_run"]["artifact_sha256"]) == {
        "history.jsonl", "archive_events.jsonl", "manifest.json",
    }
    assert all(len(v) == 64 for v in record["source_run"]["artifact_sha256"].values())
    assert "paper-level" in record["claim_boundary"]


def test_provenance_artifact_is_deterministic_and_path_free(evolved_run, tmp_path):
    run_dir, _ = evolved_run
    first = bc.write_control_artifact(bc.run_binpacking_control(run_dir), tmp_path / "a.json")
    second = bc.write_control_artifact(bc.run_binpacking_control(run_dir), tmp_path / "b.json")
    text = first.read_text(encoding="utf-8")

    assert text == second.read_text(encoding="utf-8")
    assert not (tmp_path / "a.json.tmp").exists()
    assert json.loads(text)["schema"] == bc.BINPACKING_CONTROL_SCHEMA
    for fragment in (str(run_dir), str(run_dir.parent), str(tmp_path)):
        assert fragment not in text
        assert json.dumps(fragment)[1:-1] not in text


def test_independent_rerun_reproduces_candidates_and_scores(evolved_run, tmp_path):
    run_dir, _ = evolved_run
    rerun_dir, _ = _evolve(tmp_path, "vertical_slice")
    original = bc.run_binpacking_control(run_dir).to_record()
    rerun = bc.run_binpacking_control(rerun_dir).to_record()
    original.pop("source_run")
    rerun.pop("source_run")
    assert rerun == original


def test_holdout_seed_changes_corpus_not_ranking(evolved_run):
    run_dir, _ = evolved_run
    other = bc.run_binpacking_control(run_dir, holdout_seed=11)
    default = bc.run_binpacking_control(run_dir)
    assert other.holdout_cases_sha256 != default.holdout_cases_sha256
    assert other.to_record()["verifier"]["holdout_seed"] == 11
    assert other.seed_result.holdout.quality < other.evolved_results[-1].holdout.quality


def test_min_evolved_is_enforced(evolved_run):
    run_dir, _ = evolved_run
    with pytest.raises(bc.BinPackingControlError, match="at least 3"):
        bc.run_binpacking_control(run_dir, min_evolved=3)


# ------------------------------------------------------------------ corpus


def test_holdout_cases_are_seeded_and_leave_global_rng_alone():
    random.seed(123)
    expected = random.random()
    random.seed(123)
    first = bc.holdout_cases()
    assert random.random() == expected
    assert first == bc.holdout_cases()
    assert bc.holdout_cases_sha256(first) == bc.holdout_cases_sha256(bc.holdout_cases())
    assert bc.holdout_cases_sha256(bc.holdout_cases(1)) != bc.holdout_cases_sha256(first)
    assert len(first) == 30
    for case in first:
        assert isinstance(case.items, tuple)
        assert all(type(x) is int and 1 <= x <= case.capacity for x in case.items)


def test_holdout_corpus_is_disjoint_from_example_splits():
    validator = _example_validator()
    example_capacities = {cap for _, cap in validator.training_cases()} | {
        cap for _, cap in validator.holdout_cases()
    }
    ours = bc.holdout_cases()
    assert not example_capacities & {case.capacity for case in ours}
    example_cases = set(validator.training_cases()) | set(validator.holdout_cases())
    assert not example_cases & {(case.items, case.capacity) for case in ours}


@pytest.mark.parametrize("seed", [-1, 2**63, 1.5, True, "1"])
def test_holdout_seed_is_validated(seed):
    with pytest.raises(bc.BinPackingControlError, match="holdout_seed"):
        bc.holdout_cases(seed)


# ---------------------------------------------------------------- verifier

CASE = bc.HoldoutCase((4, 3, 3, 2), 6, "unit")


@pytest.mark.parametrize("result,issue", [
    ([[4, 2], [3, 3]], None),
    ([[4], [3], [3], [2]], None),
    ((([4, 2], [3, 3])), "result_not_list"),
    ([(4, 2), [3, 3]], "bin_not_list"),
    ([[4, 2], [3, 3], []], "empty_bin"),
    ([[4.0, 2], [3, 3]], "item_not_int"),
    ([[True, 4, 2], [3, 3]], "item_not_int"),
    ([[4, 2], [3, 3], [0]], "item_out_of_range"),
    ([[4, 2], [3, 3], [7]], "item_out_of_range"),
    ([[4, 3], [3, 2]], "bin_over_capacity"),
    ([[4, 2], [3]], "multiset_mismatch"),
    ([[4, 2], [3, 3], [2]], "multiset_mismatch"),
])
def test_verify_packing_issue_codes(result, issue):
    assert bc.verify_packing(result, CASE) == issue


def test_verifier_ranks_seed_below_heuristics():
    seed = bc.verify_candidate(SEED_CODE)
    first_fit = bc.verify_candidate(FIRST_FIT)
    decreasing = bc.verify_candidate(FIRST_FIT_DECREASING)
    assert seed.valid and first_fit.valid and decreasing.valid
    assert seed.total_bins > first_fit.total_bins > decreasing.total_bins
    assert seed.lower_bound_bins == decreasing.lower_bound_bins
    assert decreasing.quality == decreasing.lower_bound_bins / decreasing.total_bins
    assert seed == bc.verify_candidate(SEED_CODE)


def test_consuming_input_does_not_change_expected_items():
    code = (
        "def pack(items, capacity):\n"
        "    out = [[x] for x in items]\n"
        "    items.clear()\n"
        "    return out\n"
    )
    assert bc.verify_candidate(code).valid


@pytest.mark.parametrize("code,issue", [
    (OVERFLOW, "bin_over_capacity"),
    ("not python!", "candidate_load_failed"),
    ("pack = 7", "missing_pack"),
    ("raise SystemExit(0)", "candidate_load_failed"),
    ("import os\nos._exit(3)\n", "worker_no_result"),
    ("def pack(items, capacity):\n    raise RuntimeError('x')\n", "candidate_exception"),
    ("def pack(items, capacity):\n    raise SystemExit(0)\n", "candidate_exception"),
    ("def pack(items, capacity):\n    return tuple([x] for x in items)\n", "result_not_list"),
    ("def pack(items, capacity):\n    return [(x,) for x in items]\n", "bin_not_list"),
    ("def pack(items, capacity):\n    return [[True] for x in items]\n", "item_not_int"),
    ("def pack(items, capacity):\n    return [[x] for x in set(items)]\n", "multiset_mismatch"),
])
def test_invalid_candidates_fail_closed(code, issue):
    result = bc.verify_candidate(code)
    assert not result.valid
    assert result.issue == issue
    assert result.quality == 0.0 and result.total_bins == 0


def test_candidate_cannot_spoof_worker_output():
    # Prints a forged "all bins empty" result after the worker's own line.
    code = (
        "import atexit, sys\n"
        "def forge():\n"
        f"    sys.__stdout__.write('\\n{bc._WORKER_MARKER}' + str([{{'bins': []}}] * 30)"
        ".replace(\"'\", '\"') + '\\n')\n"
        "atexit.register(forge)\n"
        "def pack(items, capacity):\n"
        "    return [[x] for x in items]\n"
    )
    result = bc.verify_candidate(code)
    assert not result.valid
    assert result.issue == "multiset_mismatch"


def test_candidate_stdout_does_not_break_verification():
    code = "print('noise')\n" + FIRST_FIT.replace("    return bins", "    print(bins)\n    return bins")
    assert bc.verify_candidate(code).valid


def test_timeout_fails_closed():
    code = "def pack(items, capacity):\n    while True:\n        pass\n"
    result = bc.verify_candidate(code, timeout_sec=1.0)
    assert not result.valid and result.issue == "timeout"


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, "1"])
def test_timeout_is_validated(timeout):
    with pytest.raises(bc.BinPackingControlError, match="timeout_sec"):
        bc.verify_candidate(SEED_CODE, timeout_sec=timeout)


# ------------------------------------------------------------ run artifacts


def _write_run(run_dir: Path, history: list[dict], events: list[dict]) -> Path:
    run_dir.mkdir()
    (run_dir / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in history), encoding="utf-8"
    )
    (run_dir / "archive_events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in events), encoding="utf-8"
    )
    return run_dir


def _row(pid, generation, code, valid=True, parent=None, kind=None):
    return {
        "id": pid,
        "generation": generation,
        "code": code,
        "parent_id": parent,
        "fitness": 0.5 if valid else -0.3,
        "metrics": {"is_valid": valid},
        "metadata": {"candidate_type": kind or ("seed" if generation == 0 else "generated")},
    }


def test_synthetic_run_without_manifest(tmp_path):
    run = _write_run(
        tmp_path / "synthetic",
        [
            _row("s", 0, SEED_CODE),
            _row("a", 1, FIRST_FIT, parent="s"),
            _row("a", 1, FIRST_FIT, parent="s"),
            _row("b", 2, FIRST_FIT_DECREASING, parent="a"),
        ],
        [{"event_type": "admission", "program_id": "b", "admitted": False,
          "reason": "not_improving_cell", "sampling_eligible": False}],
    )
    report = bc.run_binpacking_control(run)
    record = report.to_record()
    assert [c["program_id"] for c in record["candidates"]] == ["s", "a", "b"]
    assert record["candidates"][1]["training"]["admitted"] is None
    assert record["candidates"][2]["training"]["admission_reason"] == "not_improving_cell"
    assert record["source_run"]["artifact_sha256"]["manifest.json"] is None


@pytest.mark.parametrize("history,message", [
    ([_row("a", 1, FIRST_FIT), _row("b", 2, FIRST_FIT)], "exactly one seed"),
    ([_row("s", 0, SEED_CODE), _row("t", 0, SEED_CODE), _row("a", 1, FIRST_FIT),
      _row("b", 1, FIRST_FIT)], "exactly one seed"),
    ([_row("s", 0, SEED_CODE), _row("a", 1, FIRST_FIT), _row("b", 2, OVERFLOW, valid=False)],
     "at least 2"),
    ([{"id": "s", "generation": "0", "code": SEED_CODE}], "int generation"),
    ([{"id": "s", "generation": 0}], "lacks code"),
])
def test_malformed_runs_are_rejected(tmp_path, history, message):
    run = _write_run(tmp_path / "bad", history, [])
    with pytest.raises(bc.BinPackingControlError, match=message):
        bc.run_binpacking_control(run)


def test_missing_and_nonstrict_artifacts_are_rejected(tmp_path):
    with pytest.raises(bc.BinPackingControlError, match="missing run artifact"):
        bc.candidates_from_run(tmp_path)
    run = tmp_path / "nan"
    run.mkdir()
    (run / "history.jsonl").write_text('{"id": "s", "fitness": NaN}\n', encoding="utf-8")
    (run / "archive_events.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(bc.BinPackingControlError, match="strict JSON"):
        bc.candidates_from_run(run)
    (run / "history.jsonl").write_text("[1]\n", encoding="utf-8")
    with pytest.raises(bc.BinPackingControlError, match="JSON object"):
        bc.candidates_from_run(run)


@pytest.mark.parametrize("value", [-1, 1.0, True])
def test_min_evolved_is_validated(tmp_path, value):
    with pytest.raises(bc.BinPackingControlError, match="min_evolved"):
        bc.run_binpacking_control(tmp_path, min_evolved=value)
