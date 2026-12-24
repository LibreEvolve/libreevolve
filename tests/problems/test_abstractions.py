"""Offline tests for the four candidate abstraction schemas and loader hooks."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.problems.abstractions import (
    CANDIDATE_ABSTRACTION_SCHEMA,
    ArtifactIdentity,
    CandidateAbstraction,
    CandidateAbstractionSpec,
    CoevolutionSpec,
    ConstructorFunctionSpec,
    ConstructorRole,
    DirectSolutionSpec,
    EntrypointSpec,
    SearchAlgorithmSpec,
    bind_candidate,
    bind_problem_seeds,
    bytes_sha256,
)
from libreevolve.problems.loader import Problem

DIRECT = {"kind": "direct_solution", "direct_solution": {"path": "solution.json"}}
CONSTRUCTOR = {
    "kind": "constructor_function",
    "constructor_function": {
        "entrypoint": {"path": "main.py", "function": "construct", "parameters": ["n"]}
    },
}
SEARCH = {
    "kind": "search_algorithm",
    "search_algorithm": {
        "entrypoint": {
            "path": "search.py",
            "function": "search",
            "parameters": ["start", "budget_s"],
        },
        "budget_parameter": "budget_s",
        "time_budget_seconds": 5,
        "initial_solution": "problem_seed",
        "solution_parameter": "start",
    },
}
COEVOLUTION = {
    "kind": "coevolution",
    "coevolution": {
        "solution": {"path": "state/solution.json"},
        "search": {
            "entrypoint": {
                "path": "search.py",
                "function": "improve",
                "parameters": ["current", "budget_s"],
            },
            "budget_parameter": "budget_s",
            "time_budget_seconds": 2.5,
            "solution_parameter": "current",
        },
        "max_rounds": 4,
        "schedule": "joint",
    },
}
VALID = {"direct": DIRECT, "constructor": CONSTRUCTOR, "search": SEARCH, "coevolution": COEVOLUTION}

CONSTRUCTOR_SRC = "def construct(n, scale=1):\n    return [i * scale for i in range(n)]\n"
SEARCH_SRC = "def search(start, budget_s):\n    return start\n"
IMPROVE_SRC = "def improve(current, budget_s, *, seed=0):\n    return current\n"


def _workspace(files: dict[str, str], primary: str | None = None) -> CandidateWorkspace:
    return CandidateWorkspace(dict(files), primary or next(iter(files)))


# -- schema acceptance --------------------------------------------------------


@pytest.mark.parametrize("label", sorted(VALID))
def test_each_abstraction_accepts_valid_definition_and_round_trips(label):
    spec = CandidateAbstractionSpec.from_mapping(copy.deepcopy(VALID[label]))
    assert spec.kind.value == VALID[label]["kind"]
    record = spec.to_record()
    assert record["schema"] == CANDIDATE_ABSTRACTION_SCHEMA
    json.dumps(record, allow_nan=False)
    assert CandidateAbstractionSpec.from_record(json.loads(json.dumps(record))) == spec


def test_roles_map_to_constructor_roles():
    assert {item: item.role for item in CandidateAbstraction} == {
        CandidateAbstraction.DIRECT_SOLUTION: ConstructorRole.RAW,
        CandidateAbstraction.CONSTRUCTOR_FUNCTION: ConstructorRole.CONSTRUCTOR,
        CandidateAbstraction.SEARCH_ALGORITHM: ConstructorRole.SEARCH,
        CandidateAbstraction.COEVOLUTION: ConstructorRole.COEVOLUTION,
    }


def test_defaults_are_filled():
    direct = CandidateAbstractionSpec.from_mapping(DIRECT)
    assert direct.detail == DirectSolutionSpec("solution.json", "json")
    coevolution = CandidateAbstractionSpec.from_mapping(COEVOLUTION).detail
    assert isinstance(coevolution, CoevolutionSpec)
    assert coevolution.search.initial_solution == "problem_seed"
    assert coevolution.paths == ("state/solution.json", "search.py")
    search = SearchAlgorithmSpec(EntrypointSpec("s.py", "run", ("t",)), "t", 1)
    assert search.initial_solution == "none" and search.time_budget_seconds == 1.0


def test_paths_are_normalized():
    spec = EntrypointSpec("pkg\\mod.py", "run")
    assert spec.path == "pkg/mod.py"


# -- schema rejection ---------------------------------------------------------


def _mutate(label: str, mutate) -> dict:
    record = copy.deepcopy(VALID[label])
    mutate(record)
    return record


MALFORMED = [
    ("not a mapping", ["direct_solution"]),
    ("unknown kind", {"kind": "genetic", "genetic": {}}),
    ("missing kind", {"direct_solution": {"path": "s.json"}}),
    ("missing detail", {"kind": "direct_solution"}),
    ("two details", {**DIRECT, "constructor_function": CONSTRUCTOR["constructor_function"]}),
    ("wrong detail", {"kind": "direct_solution", "constructor_function": {}}),
    ("unknown key", _mutate("direct", lambda r: r["direct_solution"].update(extra=1))),
    ("bad format", _mutate("direct", lambda r: r["direct_solution"].update(format="yaml"))),
    ("absolute path", _mutate("direct", lambda r: r["direct_solution"].update(path="/etc/x"))),
    ("escaping path", _mutate("direct", lambda r: r["direct_solution"].update(path="../x.json"))),
    (
        "non-python entrypoint",
        _mutate("constructor", lambda r: r["constructor_function"]["entrypoint"].update(path="m.txt")),
    ),
    (
        "bad function name",
        _mutate("constructor", lambda r: r["constructor_function"]["entrypoint"].update(function="1x")),
    ),
    (
        "keyword function name",
        _mutate("constructor", lambda r: r["constructor_function"]["entrypoint"].update(function="class")),
    ),
    (
        "duplicate parameters",
        _mutate(
            "constructor",
            lambda r: r["constructor_function"]["entrypoint"].update(parameters=["n", "n"]),
        ),
    ),
    (
        "parameters not a list",
        _mutate("constructor", lambda r: r["constructor_function"]["entrypoint"].update(parameters="n")),
    ),
    ("budget not a parameter", _mutate("search", lambda r: r["search_algorithm"].update(budget_parameter="t"))),
    ("zero budget", _mutate("search", lambda r: r["search_algorithm"].update(time_budget_seconds=0))),
    (
        "infinite budget",
        _mutate("search", lambda r: r["search_algorithm"].update(time_budget_seconds=float("inf"))),
    ),
    ("bool budget", _mutate("search", lambda r: r["search_algorithm"].update(time_budget_seconds=True))),
    ("bad initial", _mutate("search", lambda r: r["search_algorithm"].update(initial_solution="random"))),
    (
        "seed without parameter",
        _mutate("search", lambda r: r["search_algorithm"].update(solution_parameter=None)),
    ),
    (
        "parameter without seed",
        _mutate("search", lambda r: r["search_algorithm"].update(initial_solution="none")),
    ),
    (
        "solution equals budget",
        _mutate("search", lambda r: r["search_algorithm"].update(solution_parameter="budget_s")),
    ),
    ("zero rounds", _mutate("coevolution", lambda r: r["coevolution"].update(max_rounds=0))),
    ("float rounds", _mutate("coevolution", lambda r: r["coevolution"].update(max_rounds=2.0))),
    ("bad schedule", _mutate("coevolution", lambda r: r["coevolution"].update(schedule="random"))),
    (
        "coevolution search without solution",
        _mutate(
            "coevolution",
            lambda r: r["coevolution"]["search"].update(
                initial_solution="none", solution_parameter=None
            ),
        ),
    ),
    (
        "coevolution shared file",
        _mutate("coevolution", lambda r: r["coevolution"]["solution"].update(path="search.py")),
    ),
    ("coevolution missing search", _mutate("coevolution", lambda r: r["coevolution"].pop("search"))),
]


@pytest.mark.parametrize("label,record", MALFORMED, ids=[item[0] for item in MALFORMED])
def test_malformed_configurations_are_rejected(label, record):
    with pytest.raises(ValueError):
        CandidateAbstractionSpec.from_mapping(record)


def test_detail_type_must_match_kind():
    with pytest.raises(ValueError, match="requires a ConstructorFunctionSpec"):
        CandidateAbstractionSpec(
            CandidateAbstraction.CONSTRUCTOR_FUNCTION, DirectSolutionSpec("s.json")
        )
    with pytest.raises(ValueError):
        CandidateAbstractionSpec("direct_solution", DirectSolutionSpec("s.json"))  # type: ignore[arg-type]


def test_record_rejects_wrong_schema_version_or_noncanonical_form():
    record = CandidateAbstractionSpec.from_mapping(CONSTRUCTOR).to_record()
    for bad in (
        {**record, "schema": "other"},
        {**record, "version": 2},
        {**record, "version": True},
        {key: value for key, value in record.items() if key != "schema"},
    ):
        with pytest.raises(ValueError):
            CandidateAbstractionSpec.from_record(bad)
    stripped = copy.deepcopy(record)
    del stripped["constructor_function"]["entrypoint"]["parameters"]
    with pytest.raises(ValueError, match="canonical"):
        CandidateAbstractionSpec.from_record(stripped)


# -- loader hooks -------------------------------------------------------------


def test_bind_direct_solution_parses_json_and_identifies_file():
    text = '{"points": [1, 2, 3]}\n'
    workspace = _workspace({"solution.json": text, "main.py": "x = 1\n"}, "main.py")
    spec = CandidateAbstractionSpec.from_mapping(DIRECT)
    binding = bind_candidate(spec, workspace)
    assert binding.solution == {"points": [1, 2, 3]}
    assert binding.component("solution") == ArtifactIdentity(
        "solution", bytes_sha256(text.encode("utf-8")), ConstructorRole.RAW
    )
    binding.workspace_identity.verify_workspace(workspace)
    with pytest.raises(ValueError, match="no entry point"):
        binding.call_plan()
    with pytest.raises(KeyError):
        binding.component("search")


def test_bind_text_solution_keeps_raw_text():
    spec = CandidateAbstractionSpec(
        CandidateAbstraction.DIRECT_SOLUTION, DirectSolutionSpec("answer.txt", "text")
    )
    assert bind_candidate(spec, _workspace({"answer.txt": "abc"})).solution == "abc"


@pytest.mark.parametrize("text", ["{not json", '{"x": NaN}', '[Infinity]'])
def test_bind_rejects_bad_or_non_finite_json(text):
    spec = CandidateAbstractionSpec.from_mapping(DIRECT)
    with pytest.raises(ValueError, match="valid JSON"):
        bind_candidate(spec, _workspace({"solution.json": text}))


def test_bind_constructor_and_call_plan():
    spec = CandidateAbstractionSpec.from_mapping(CONSTRUCTOR)
    binding = bind_candidate(spec, _workspace({"main.py": CONSTRUCTOR_SRC}))
    assert binding.component("constructor").role is ConstructorRole.CONSTRUCTOR
    plan = binding.call_plan({"n": 8})
    assert plan.to_record() == {"path": "main.py", "function": "construct", "arguments": {"n": 8}}
    for bad in ({}, {"n": 1, "m": 2}, {"n": float("nan")}, {"n": object()}):
        with pytest.raises(ValueError):
            binding.call_plan(bad)


def test_bind_search_fills_budget_and_requires_seed_argument():
    spec = CandidateAbstractionSpec.from_mapping(SEARCH)
    binding = bind_candidate(spec, _workspace({"search.py": SEARCH_SRC}))
    plan = binding.call_plan({"start": [3, 1, 2]})
    assert plan.arguments == (("start", [3, 1, 2]), ("budget_s", 5.0))
    with pytest.raises(ValueError, match="seed solution"):
        binding.call_plan()
    with pytest.raises(ValueError, match="must not set"):
        binding.call_plan({"start": [], "budget_s": 99})


def test_bind_coevolution_identifies_both_components_and_feeds_solution():
    solution_text = "[5, 4, 3]"
    workspace = _workspace(
        {"search.py": IMPROVE_SRC, "state/solution.json": solution_text}, "search.py"
    )
    spec = CandidateAbstractionSpec.from_mapping(COEVOLUTION)
    binding = bind_candidate(spec, workspace, name="pair-0")
    assert [item.name for item in binding.components] == ["solution", "search"]
    assert {item.role for item in binding.components} == {ConstructorRole.COEVOLUTION}
    binding.component("search").verify_bytes(IMPROVE_SRC.encode("utf-8"))
    binding.component("solution").verify_bytes(solution_text.encode("utf-8"))
    assert binding.workspace_identity.name == "pair-0"
    plan = binding.call_plan()
    assert plan.to_record()["arguments"] == {"current": [5, 4, 3], "budget_s": 2.5}
    with pytest.raises(ValueError, match="must not set"):
        binding.call_plan({"current": []})


def test_coevolution_identity_changes_when_either_component_changes():
    spec = CandidateAbstractionSpec.from_mapping(COEVOLUTION)
    base = {"search.py": IMPROVE_SRC, "state/solution.json": "[1]"}
    first = bind_candidate(spec, _workspace(base, "search.py"))
    moved = bind_candidate(spec, _workspace({**base, "state/solution.json": "[2]"}, "search.py"))
    tuned = bind_candidate(
        spec, _workspace({**base, "search.py": IMPROVE_SRC + "\n# tuned\n"}, "search.py")
    )
    assert first.component("search") == moved.component("search")
    assert first.component("solution") != moved.component("solution")
    assert first.component("solution") == tuned.component("solution")
    assert first.component("search") != tuned.component("search")


BAD_ENTRYPOINTS = [
    ("missing file", {"other.py": CONSTRUCTOR_SRC}),
    ("syntax error", {"main.py": "def construct(n):\n  return (\n"}),
    ("missing function", {"main.py": "def build(n):\n    return n\n"}),
    ("nested function", {"main.py": "class A:\n    def construct(self, n):\n        return n\n"}),
    ("async function", {"main.py": "async def construct(n):\n    return n\n"}),
    ("wrong parameter", {"main.py": "def construct(size):\n    return size\n"}),
    ("extra required", {"main.py": "def construct(n, m):\n    return n\n"}),
    ("positional only", {"main.py": "def construct(n, /):\n    return n\n"}),
    ("required kw-only", {"main.py": "def construct(n, *, mode):\n    return n\n"}),
]


@pytest.mark.parametrize("label,files", BAD_ENTRYPOINTS, ids=[item[0] for item in BAD_ENTRYPOINTS])
def test_bind_rejects_non_conforming_entrypoints(label, files):
    spec = CandidateAbstractionSpec.from_mapping(CONSTRUCTOR)
    with pytest.raises(ValueError):
        bind_candidate(spec, _workspace(files))


def test_bind_never_executes_candidate_code(tmp_path):
    marker = tmp_path / "ran.txt"
    source = (
        f"open({str(marker)!r}, 'w').write('x')\n"
        "def construct(n):\n    return n\n"
    )
    spec = CandidateAbstractionSpec.from_mapping(CONSTRUCTOR)
    bind_candidate(spec, _workspace({"main.py": source}))
    assert not marker.exists()


def test_bind_rejects_binary_solution_file():
    workspace = CandidateWorkspace({"main.py": "x = 1\n", "solution.json": b"\x00\x01"}, "main.py")
    with pytest.raises(ValueError):
        bind_candidate(CandidateAbstractionSpec.from_mapping(DIRECT), workspace)


def test_bind_rejects_wrong_argument_types():
    spec = CandidateAbstractionSpec.from_mapping(DIRECT)
    with pytest.raises(ValueError):
        bind_candidate(DIRECT, _workspace({"solution.json": "1"}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        bind_candidate(spec, {"solution.json": "1"})  # type: ignore[arg-type]


def _problem(tmp_path: Path, programs: list[str]) -> Problem:
    return Problem(
        name="abstraction-fixture",
        task_description="t",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=tmp_path / "validate.py",
        initial_programs=programs,
        problem_dir=tmp_path,
    )


def test_bind_problem_seeds_checks_every_seed(tmp_path):
    spec = CandidateAbstractionSpec.from_mapping(CONSTRUCTOR)
    problem = _problem(tmp_path, [CONSTRUCTOR_SRC, "def construct(n):\n    return [n]\n"])
    bindings = bind_problem_seeds(spec, problem)
    assert [item.workspace_identity.name for item in bindings] == ["seed-0", "seed-1"]
    bad = _problem(tmp_path, [CONSTRUCTOR_SRC, "def construct():\n    return []\n"])
    with pytest.raises(ValueError, match="parameters"):
        bind_problem_seeds(spec, bad)
    with pytest.raises(ValueError, match="no seed"):
        bind_problem_seeds(spec, _problem(tmp_path, []))


def test_bind_problem_seed_workspaces(tmp_path):
    spec = CandidateAbstractionSpec.from_mapping(COEVOLUTION)
    problem = _problem(tmp_path, [])
    problem.initial_workspaces = [
        _workspace({"search.py": IMPROVE_SRC, "state/solution.json": "[0]"}, "search.py")
    ]
    (binding,) = bind_problem_seeds(spec, problem)
    assert binding.solution == [0]
