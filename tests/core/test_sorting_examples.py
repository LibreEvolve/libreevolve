"""Offline tests for the sorting, sorting_network_8 and sorting_network_9
examples and the archived sorting_ttt_rl trace (#257).

Every check is local and deterministic. No model requests are made.
"""

from __future__ import annotations

import importlib.util
from itertools import product
import json
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys

from click.testing import CliRunner
import pytest
import yaml

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.core.reference_verifier import (
    STATUS_COMPLETED,
    pin_reference_bundle,
    run_reference_verification,
)
from libreevolve.problems.loader import load_problem

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "libreevolve/problems/examples"
TRACE = REPO / "examples/runs/sorting_ttt_rl"


def _load_validator(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_validate", EXAMPLES / name / "validate.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(name: str) -> str:
    return (EXAMPLES / name / "initial_programs" / "seed.py").read_text(encoding="utf-8")


SORTING = _load_validator("sorting")
NETWORKS = {8: _load_validator("sorting_network_8"), 9: _load_validator("sorting_network_9")}
WIRES = sorted(NETWORKS)

NETWORK_REASONS = {
    "candidate_load_failed",
    "missing_network",
    "candidate_raised",
    "malformed_output",
    "too_many_comparators",
    "malformed_comparator",
    "comparator_out_of_range",
    "self_comparator",
    "too_deep",
    "unsorted",
}

# Known-good fixture networks, checked here independently of the verifier.
NETWORK_19_FOR_8 = [
    (0, 2), (1, 3), (4, 6), (5, 7), (0, 4), (1, 5), (2, 6), (3, 7), (0, 1), (2, 3),
    (4, 5), (6, 7), (2, 4), (3, 5), (1, 4), (3, 6), (1, 2), (3, 4), (5, 6),
]
NETWORK_25_FOR_9 = [
    (0, 1), (3, 4), (6, 7), (1, 2), (4, 5), (7, 8), (0, 1), (3, 4), (6, 7), (0, 3),
    (3, 6), (0, 3), (1, 4), (4, 7), (1, 4), (2, 5), (5, 8), (2, 5), (1, 3), (5, 7),
    (2, 6), (4, 6), (2, 4), (2, 3), (5, 6),
]


def _bubble(n: int) -> list[tuple[int, int]]:
    return [(i, i + 1) for end in range(n - 1, 0, -1) for i in range(end)]


def _independent_sorted_count(n: int, network) -> int:
    """Brute-force 0-1 check written separately from the verifier."""
    count = 0
    for values in product((0, 1), repeat=n):
        wires = list(values)
        for i, j in network:
            lo, hi = min(i, j), max(i, j)
            if wires[lo] > wires[hi]:
                wires[lo], wires[hi] = wires[hi], wires[lo]
        count += wires == sorted(values)
    return count


def _program(network) -> str:
    return f"def network(n):\n    return {network!r}\n"


# --- loading and seeds -------------------------------------------------------


@pytest.mark.parametrize("name", ["sorting", "sorting_network_8", "sorting_network_9"])
def test_examples_load_and_satisfy_evaluate_contract(name):
    problem = load_problem(EXAMPLES / name)
    assert problem.name == name
    preflight_evaluator_contracts(problem)
    assert "def evaluate(code: str) -> dict" in (EXAMPLES / name / "validate.py").read_text()


@pytest.mark.parametrize("name", ["sorting", "sorting_network_8", "sorting_network_9"])
def test_validators_are_stdlib_only_under_isolated_mode(name, tmp_path):
    # Only the validator is copied, so nothing from the repository is importable.
    shutil.copyfile(EXAMPLES / name / "validate.py", tmp_path / "verify.py")
    (tmp_path / "seed.py").write_text(_seed(name), encoding="utf-8")
    script = (
        "import json, runpy, sys\n"
        "ns = runpy.run_path('verify.py')\n"
        "r = ns['evaluate'](open('seed.py', encoding='utf-8').read())\n"
        "print(json.dumps(r, sort_keys=True))\n"
        "assert not [m for m in sys.modules if m.startswith('libreevolve')]\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script],
        cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["is_valid"] is True
    assert not (tmp_path / "__pycache__").exists()


def test_sorting_seed_scores_one_through_cascade_evaluator():
    problem = load_problem(EXAMPLES / "sorting")
    result = CascadeEvaluator(problem).evaluate(_seed("sorting"), None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"accuracy": 1.0, "is_valid": True}
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs["failures"] == [] and outputs["case_count"] == len(SORTING.CASES)


@pytest.mark.parametrize(("n", "count", "depth"), [(8, 28, 13), (9, 36, 15)])
def test_network_seed_is_valid_through_cascade_evaluator(n, count, depth):
    problem = load_problem(EXAMPLES / f"sorting_network_{n}")
    result = CascadeEvaluator(problem).evaluate(_seed(f"sorting_network_{n}"), None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    module = NETWORKS[n]
    assert result.metrics == {
        "network_score": module.network_score(count, depth),
        "comparator_count": float(count),
        "depth": float(depth),
        "is_valid": True,
    }
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs["sorted_input_count"] == outputs["binary_inputs_checked"] == 2**n
    assert outputs["reason"] is None


@pytest.mark.parametrize("n", WIRES)
def test_unsorted_network_through_cascade_reports_typed_reason(n):
    problem = load_problem(EXAMPLES / f"sorting_network_{n}")
    result = CascadeEvaluator(problem).evaluate(_program(_bubble(n)[:-1]), None)
    assert not result.is_valid
    assert result.error == "domain_invalid"
    assert result.metrics["network_score"] == 0.0
    assert result.metadata["program_outputs"]["value"]["reason"] == "unsorted"


@pytest.mark.parametrize("name", ["sorting", "sorting_network_8"])
def test_hanging_candidate_is_stopped_by_the_evaluator_timeout(name):
    problem = load_problem(EXAMPLES / name)
    entry = "sort_list(lst)" if name == "sorting" else "network(n=8)"
    hang = f"def {entry}:\n    while True:\n        pass\n"
    result = CascadeEvaluator(problem, timeout_sec=2.0).evaluate(hang, None)
    assert not result.is_valid
    assert result.error == "timeout"


# --- sorting network verifier ------------------------------------------------


@pytest.mark.parametrize(
    ("n", "network", "count", "depth"),
    [(8, NETWORK_19_FOR_8, 19, 6), (9, NETWORK_25_FOR_9, 25, 9)],
)
def test_known_good_fixture_networks_are_valid(n, network, count, depth):
    assert _independent_sorted_count(n, network) == 2**n
    verdict = NETWORKS[n].verify(network)
    assert verdict["is_valid"] is True and verdict["reason"] is None
    assert (verdict["comparator_count"], verdict["depth"]) == (count, depth)
    assert verdict["network_score"] == NETWORKS[n].network_score(count, depth)


@pytest.mark.parametrize("n", WIRES)
def test_sorted_input_count_matches_an_independent_brute_force(n):
    module = NETWORKS[n]
    rng = random.Random(n)
    for _ in range(20):
        network = [tuple(rng.sample(range(n), 2)) for _ in range(rng.randint(0, 3 * n))]
        verdict = module.verify(network)
        expected = _independent_sorted_count(n, network)
        if expected == 2**n:
            assert verdict["is_valid"] is True
        else:
            assert verdict["reason"] == "unsorted"
            assert verdict["sorted_input_count"] == expected
            bits = verdict["counterexample"]
            out = list(bits)
            for i, j in network:
                lo, hi = min(i, j), max(i, j)
                if out[lo] > out[hi]:
                    out[lo], out[hi] = out[hi], out[lo]
            assert out != sorted(bits)


@pytest.mark.parametrize("n", WIRES)
def test_every_single_comparator_removal_from_the_seed_is_unsorted(n):
    module = NETWORKS[n]
    seed = _bubble(n)
    for index in range(len(seed)):
        assert module.verify(seed[:index] + seed[index + 1:])["reason"] == "unsorted"


@pytest.mark.parametrize("n", WIRES)
def test_pair_order_is_normalized(n):
    module = NETWORKS[n]
    flipped = [(j, i) for i, j in _bubble(n)]
    assert module.verify(flipped) == module.verify(_bubble(n))
    assert module.verify([list(pair) for pair in _bubble(n)]) == module.verify(_bubble(n))


def _deep(n: int) -> list[tuple[int, int]]:
    return [(0, 1)] * (NETWORKS[n].MAX_DEPTH + 1) + _bubble(n)


@pytest.mark.parametrize("n", WIRES)
@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (lambda n: _bubble(n) + [(0, n)], "comparator_out_of_range"),
        (lambda n: _bubble(n) + [(-1, 0)], "comparator_out_of_range"),
        (lambda n: _bubble(n) + [(n + 5, 1)], "comparator_out_of_range"),
        (lambda n: _bubble(n) + [(3, 3)], "self_comparator"),
        (lambda n: _bubble(n) + [(0, 1, 2)], "malformed_comparator"),
        (lambda n: _bubble(n) + [(0,)], "malformed_comparator"),
        (lambda n: _bubble(n) + [(True, 1)], "malformed_comparator"),
        (lambda n: _bubble(n) + [(0.0, 1)], "malformed_comparator"),
        (lambda n: _bubble(n) + [("0", "1")], "malformed_comparator"),
        (lambda n: _bubble(n) + [7], "malformed_comparator"),
        (lambda n: None, "malformed_output"),
        (lambda n: {"comparators": _bubble(n)}, "malformed_output"),
        (lambda n: iter(_bubble(n)), "malformed_output"),
        (lambda n: [(0, 1)] * (NETWORKS[n].MAX_COMPARATORS + 1), "too_many_comparators"),
        (_deep, "too_deep"),
        (lambda n: [], "unsorted"),
    ],
)
def test_invalid_networks_are_rejected_with_typed_reasons(n, make, reason):
    verdict = NETWORKS[n].verify(make(n))
    assert verdict["is_valid"] is False
    assert verdict["reason"] == reason
    assert verdict["network_score"] == 0.0


@pytest.mark.parametrize("n", WIRES)
def test_limits_are_inclusive(n):
    module = NETWORKS[n]
    layer = [(2 * k, 2 * k + 1) for k in range(n // 2)]  # disjoint, so shallow
    extra = module.MAX_COMPARATORS - len(_bubble(n))
    at_count = [layer[k % len(layer)] for k in range(extra)] + _bubble(n)
    assert len(at_count) == module.MAX_COMPARATORS
    verdict = module.verify(at_count)
    assert verdict["is_valid"] is True and verdict["comparator_count"] == module.MAX_COMPARATORS
    at_depth = [(0, 1)] * (module.MAX_DEPTH - 2 * n + 3) + _bubble(n)
    verdict = module.verify(at_depth)
    assert verdict["is_valid"] is True and verdict["depth"] == module.MAX_DEPTH


@pytest.mark.parametrize("n", WIRES)
def test_list_subclass_is_malformed(n):
    class Sneaky(list):
        pass

    assert NETWORKS[n].verify(Sneaky(_bubble(n)))["reason"] == "malformed_output"


@pytest.mark.parametrize("n", WIRES)
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("def network(:\n", "candidate_load_failed"),
        ("raise SystemExit(0)\n", "candidate_load_failed"),
        ("x = 1\n", "missing_network"),
        ("network = 3\n", "missing_network"),
        ("def network(n):\n    raise ValueError('boom')\n", "candidate_raised"),
        ("def network():\n    return []\n", "candidate_raised"),
        ("def network(n):\n    raise SystemExit(0)\n", "candidate_raised"),
    ],
)
def test_candidate_failures_have_typed_reasons(n, code, reason):
    metrics = NETWORKS[n].evaluate(code)
    assert metrics["is_valid"] is False
    assert metrics["outputs"]["reason"] == reason
    assert metrics["network_score"] == 0.0


@pytest.mark.parametrize("n", WIRES)
def test_hostile_container_that_raises_is_malformed(n):
    code = (
        "class Bad(tuple):\n"
        "    def __len__(self):\n"
        "        raise RuntimeError('no')\n"
        "def network(n):\n"
        "    return [Bad((0, 1))]\n"
    )
    assert NETWORKS[n].evaluate(code)["outputs"]["reason"] in {"malformed_comparator", "malformed_output"}


def test_every_network_reason_is_declared():
    for module in NETWORKS.values():
        assert {reason.value for reason in module.Rejection} == NETWORK_REASONS


@pytest.mark.parametrize("n", WIRES)
def test_score_orders_by_count_then_depth(n):
    module = NETWORKS[n]
    assert module.network_score(20, module.MAX_DEPTH) > module.network_score(21, 1)
    assert module.network_score(20, 6) > module.network_score(20, 7)
    assert 0.0 < module.network_score(module.MAX_COMPARATORS, module.MAX_DEPTH) < 1.0
    expected = 1 - (20 * (module.MAX_DEPTH + 1) + 6) / (
        (module.MAX_COMPARATORS + 1) * (module.MAX_DEPTH + 1)
    )
    assert module.network_score(20, 6) == pytest.approx(expected, abs=1e-15)


@pytest.mark.parametrize("n", WIRES)
def test_candidate_reported_score_is_ignored(n):
    code = (
        "network_score = 1.0\n"
        "comparator_count = 1\n"
        f"def network(n):\n    return {_bubble(n)!r}\n"
    )
    metrics = NETWORKS[n].evaluate(code)
    assert metrics["comparator_count"] == float(len(_bubble(n)))
    assert metrics["network_score"] == NETWORKS[n].evaluate(_seed(f"sorting_network_{n}"))["network_score"]


@pytest.mark.parametrize("n", WIRES)
def test_network_evaluation_is_deterministic_and_strict_json(n):
    seed = _seed(f"sorting_network_{n}")
    first = NETWORKS[n].evaluate(seed)
    second = NETWORKS[n].evaluate(seed)
    assert json.dumps(first, sort_keys=True, allow_nan=False) == json.dumps(second, sort_keys=True)
    assert set(first) == {"network_score", "comparator_count", "depth", "is_valid", "outputs"}


# --- sorting verifier ------------------------------------------------------


def test_sorting_cases_are_fixed_and_do_not_touch_global_random():
    state = random.getstate()
    assert SORTING.build_cases() == [list(case) for case in SORTING.CASES]
    assert random.getstate() == state
    assert len(SORTING.CASES) == 13
    assert max(len(case) for case in SORTING.CASES) == 200


@pytest.mark.parametrize(
    ("code", "accuracy", "failure"),
    [
        ("def sort_list(lst):\n    return sorted(lst)\n", 1.0, None),
        ("def sort_list(lst):\n    return sorted(lst, reverse=True)\n", None, "unsorted"),
        ("def sort_list(lst):\n    return list(lst)\n", None, "unsorted"),
        ("def sort_list(lst):\n    return sorted(lst)[1:]\n", None, "wrong_length"),
        ("def sort_list(lst):\n    return [0] * len(lst)\n", None, "not_a_permutation"),
        ("def sort_list(lst):\n    return [float(x) for x in sorted(lst)]\n", None, "non_integer_element"),
        ("def sort_list(lst):\n    return [bool(x) for x in sorted(lst)]\n", None, "non_integer_element"),
    ],
)
def test_sorting_wrong_results_stay_valid_with_typed_failures(code, accuracy, failure):
    metrics = SORTING.evaluate(code)
    assert metrics["is_valid"] is True
    outputs = metrics["outputs"]
    if failure is None:
        assert metrics["accuracy"] == accuracy and outputs["failures"] == []
    else:
        assert metrics["accuracy"] < 1.0
        assert failure in {item["reason"] for item in outputs["failures"]}
        failed = len(outputs["failures"])
        assert metrics["accuracy"] == (len(SORTING.CASES) - failed) / len(SORTING.CASES)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("def sort_list(:\n", "candidate_load_failed"),
        ("raise SystemExit(1)\n", "candidate_load_failed"),
        ("x = 1\n", "missing_sort_list"),
        ("def sort_list(lst):\n    raise ValueError\n", "candidate_raised"),
        ("def sort_list(lst):\n    return tuple(sorted(lst))\n", "malformed_output"),
        ("def sort_list(lst):\n    return (x for x in sorted(lst))\n", "malformed_output"),
        ("class L(list):\n    pass\ndef sort_list(lst):\n    return L(sorted(lst))\n", "malformed_output"),
        ("def sort_list(lst):\n    lst.sort()\n", "malformed_output"),
    ],
)
def test_sorting_invalid_candidates_have_typed_reasons(code, reason):
    metrics = SORTING.evaluate(code)
    assert metrics["is_valid"] is False
    assert metrics["accuracy"] == 0.0
    assert metrics["outputs"]["reason"] == reason


def test_sorting_input_mutation_and_later_result_mutation_cannot_cheat():
    code = (
        "kept = []\n"
        "def sort_list(lst):\n"
        "    lst.sort()\n"
        "    kept.append(lst)\n"
        "    return lst\n"
    )
    assert SORTING.evaluate(code)["accuracy"] == 1.0
    for case in SORTING.CASES:
        assert isinstance(case, tuple)


def test_sorting_reported_score_is_ignored():
    code = "accuracy = 1.0\ndef sort_list(lst):\n    return list(lst)\n"
    assert SORTING.evaluate(code)["accuracy"] < 1.0


# --- independent hash-pinned reference verifier (#585) ---------------------


def _pin(tmp_path: Path, name: str):
    bundle = tmp_path / f"{name}_reference"
    bundle.mkdir()
    shutil.copyfile(EXAMPLES / name / "validate.py", bundle / "verify.py")
    return pin_reference_bundle(bundle)


def _reference(source: str, pin, entrypoint: str):
    workspace = CandidateWorkspace(files={"main.py": source}, primary_file="main.py")
    return run_reference_verification(
        workspace, pin, entrypoint=entrypoint,
        candidate_timeout_sec=60.0, verifier_timeout_sec=60.0,
    )


@pytest.mark.parametrize("n", WIRES)
def test_reference_verifier_checks_networks_in_separate_processes(n, tmp_path):
    pin = _pin(tmp_path, f"sorting_network_{n}")
    seed = _seed(f"sorting_network_{n}")
    result = _reference(seed, pin, "network")
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True
    assert result.score == NETWORKS[n].evaluate(seed)["network_score"]
    bad = _reference(_program(_bubble(n)[1:]), pin, "network")
    assert bad.status == STATUS_COMPLETED, bad.detail
    assert bad.is_valid is False and bad.score == 0.0
    assert bad.metrics["reason"] == "unsorted"


def test_reference_verifier_checks_sorting_in_separate_processes(tmp_path):
    pin = _pin(tmp_path, "sorting")
    result = _reference(_seed("sorting"), pin, "sort_list")
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True and result.score == 1.0
    wrong = _reference("def sort_list(lst):\n    return lst\n", pin, "sort_list")
    assert wrong.status == STATUS_COMPLETED, wrong.detail
    assert wrong.is_valid is True and wrong.score < 1.0


def test_reference_score_handles_unexpected_payloads():
    for module in NETWORKS.values():
        n = module.WIRE_COUNT
        seed = [list(pair) for pair in _bubble(n)]
        assert module.reference_cases("unused") == [n]
        assert module.reference_score("unused", [n], [seed])["is_valid"] is True
        for cases, outputs in (([n + 1], [seed]), ([n], []), ([n], [seed, seed]), ([n], None)):
            verdict = module.reference_score("unused", cases, outputs)
            assert verdict["is_valid"] is False and verdict["reason"] == "malformed_output"
    cases = SORTING.reference_cases("unused")
    good = [sorted(case) for case in cases]
    assert SORTING.reference_score("unused", cases, good) == {
        "is_valid": True, "score": 1.0, "reason": None,
    }
    for bad_cases, outputs in ((cases[:-1], good[:-1]), (cases, good[:-1]), (cases, None),
                               (cases, [None] * len(cases))):
        verdict = SORTING.reference_score("unused", bad_cases, outputs)
        assert verdict == {"is_valid": False, "score": 0.0, "reason": "malformed_output"}


# --- sorting_network_9 run-protocol files ----------------------------------


SN9 = EXAMPLES / "sorting_network_9"
PROTOCOL_FILES = ["benchmark_goal_prompt.json", "benchmark_provider_profile.json", "run_contract.json"]
# Values from the experimental originals that named a real provider lane,
# a local sign-in profile or a local transcript directory.
FORBIDDEN = [
    r"gpt-", r"spark", r"auth_name", r"codex_home", r"transcript_dir", r"codex_sn9",
    r"\bcurrent\b", r"/home/", r"/Users/", r"[A-Za-z]:\\", r"https?://", r"@",
    r"\bsk-", r"api[_-]?key", r"token", r"password", r"localhost", r"\b\d{1,3}(\.\d{1,3}){3}\b",
]


def _strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


@pytest.mark.parametrize("name", PROTOCOL_FILES + ["config.yaml"])
def test_protocol_files_hold_no_accounts_keys_hosts_or_private_paths(name):
    raw = (SN9 / name).read_text(encoding="utf-8")
    # Scan decoded JSON strings, so an escaped newline is not mistaken for a path.
    text = raw if name.endswith(".yaml") else "\n".join(_strings(json.loads(raw)))
    for pattern in FORBIDDEN:
        assert not re.search(pattern, text, re.IGNORECASE), (name, pattern)


@pytest.mark.parametrize("name", PROTOCOL_FILES)
def test_protocol_files_are_placeholder_inputs_not_evidence(name):
    data = json.loads((SN9 / name).read_text(encoding="utf-8"))
    assert data["problem_id"] == "sorting_network_9"
    assert data["schema"].startswith("libreevolve.examples.")
    text = " ".join(_strings(data))
    assert "engine_default_lane" in text
    assert "not" in data["claim_boundary"]
    for path in _strings(data):
        if path.startswith("libreevolve/problems/examples/"):
            assert (REPO / path).exists(), path


def test_protocol_files_imply_no_paid_or_ci_model_call():
    profile = json.loads((SN9 / "benchmark_provider_profile.json").read_text(encoding="utf-8"))
    lane = profile["provider_lane"]
    assert lane["account"] == "operator_supplied"
    assert lane["credentials_in_repository"] is False
    assert lane["supported_in_ci"] is False
    assert lane["requires_explicit_operator_authorization"] is True
    assert lane["model_requests_from_offline_tests"] == 0
    contract = json.loads((SN9 / "run_contract.json").read_text(encoding="utf-8"))
    assert contract["auth_setup"]["requires_explicit_operator_authorization"] is True
    assert contract["validator_budget"]["max_comparators"] == NETWORKS[9].MAX_COMPARATORS
    assert contract["validator_budget"]["max_depth"] == NETWORKS[9].MAX_DEPTH
    goal = json.loads((SN9 / "benchmark_goal_prompt.json").read_text(encoding="utf-8"))
    assert goal["prompt_character_count"] == len(goal["prompt"]) <= goal["character_limit"]
    assert " ".join(contract["command"]) in goal["prompt"]


def test_sn9_config_lists_no_backends_and_builds_an_engine_config():
    from libreevolve.cli import _build_config

    raw = yaml.safe_load((SN9 / "config.yaml").read_text(encoding="utf-8"))
    assert "backends" not in raw
    problem = load_problem(SN9)
    config = _build_config(problem)
    assert config.max_generations == 20
    assert config.initial_program_validity_policy == "alphaevolve_strict"
    assert config.eval_timeout_sec == 10.0


# --- archived sorting_ttt_rl trace -----------------------------------------


def _trace_rows() -> list[dict]:
    return [
        json.loads(line)
        for line in (TRACE / "history.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_trace_rows_have_the_legacy_shape_and_valid_lineage():
    rows = _trace_rows()
    assert len(rows) == 56
    seen: set[str] = set()
    for index, row in enumerate(rows):
        assert set(row) == {"id", "code", "fitness", "generation", "parent_id", "lineage", "metadata"}
        assert row["id"] == f"sort-legacy-{index:02d}"
        assert set(row["metadata"]) <= {"prompt", "diff"}
        if index == 0:
            assert row["parent_id"] is None and row["lineage"] == [] and row["metadata"] == {}
        else:
            assert row["parent_id"] in seen
            assert row["lineage"] and row["lineage"][-1] == row["parent_id"]
            assert set(row["lineage"]) <= seen
        seen.add(row["id"])


def test_trace_best_py_matches_the_seed_row():
    rows = _trace_rows()
    best = (TRACE / "best.py").read_text(encoding="utf-8")
    assert best == rows[0]["code"]
    assert rows[0]["fitness"] == max(row["fitness"] for row in rows)


def test_trace_legacy_fitness_values_match_the_documented_meanings():
    rows = _trace_rows()
    by_id = {row["id"]: row for row in rows}
    assert {row["fitness"] for row in rows} == {1.0, -0.2, -0.4}
    for row in rows:
        if row["fitness"] == -0.4:
            assert row["code"] == by_id[row["parent_id"]]["code"]
        elif row["fitness"] == -0.2:
            with pytest.raises(SyntaxError):
                compile(row["code"], "<trace>", "exec")
        else:
            compile(row["code"], "<trace>", "exec")


def test_trace_codes_rescore_offline_with_the_current_validator():
    for row in _trace_rows():
        metrics = SORTING.evaluate(row["code"])
        if row["fitness"] == -0.2:
            assert metrics["outputs"]["reason"] == "candidate_load_failed"
        else:
            assert metrics["is_valid"] is True and metrics["accuracy"] == 1.0


@pytest.mark.parametrize("name", ["history.jsonl", "best.py", "README.md"])
def test_trace_is_sanitized(name):
    text = (TRACE / name).read_text(encoding="utf-8")
    assert not re.search(r"\b[0-9a-f]{16,}\b", text)
    assert not re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", text)
    for pattern in (r"/home/", r"/Users/", r"[A-Za-z]:\\\\", r"https?://", r"@[a-z0-9-]+\.",
                    r"\bsk-", r"api[_-]?key", r"request[_-]?id", r"hostname\s*[:=]"):
        assert not re.search(pattern, text, re.IGNORECASE), pattern


def test_trace_readme_labels_it_honestly():
    readme = " ".join((TRACE / "README.md").read_text(encoding="utf-8").split())
    assert "legacy history-only" in readme
    assert "producing model is unverified" in readme
    assert "not evidence about any named model" in readme
    assert "sort-legacy-00" in readme


def test_show_reads_the_trace_through_the_legacy_path():
    from libreevolve.cli import cli

    result = CliRunner().invoke(cli, ["show", str(TRACE)])
    assert result.exit_code == 0, result.output
    assert "legacy history-only (manifest.json missing)" in result.output


# --- documentation ---------------------------------------------------------


@pytest.mark.parametrize("name", ["sorting_network_8", "sorting_network_9"])
def test_reference_values_are_cited_without_a_reproduction_claim(name):
    readme = (EXAMPLES / name / "README.md").read_text(encoding="utf-8")
    assert "LibreEvolve makes no claim to" in readme
    assert "Section 5.3.4" in readme
    if name == "sorting_network_9":
        assert "arXiv:1405.5754" in readme and "Parberry" in readme
