"""Offline preflight of optional candidate abstraction declarations."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

import libreevolve
from libreevolve.problems.abstractions import CandidateAbstractionSpec
from libreevolve.problems.loader import load_problem


DIRECT = {"kind": "direct_solution", "direct_solution": {"path": "solution.json"}}
CONSTRUCTOR = {
    "kind": "constructor_function",
    "constructor_function": {
        "entrypoint": {"path": "main.py", "function": "construct", "parameters": ["n"]}
    },
}


def problem_dir(tmp_path: Path) -> Path:
    source = Path(libreevolve.__file__).parent / "problems/examples/hello_world"
    target = tmp_path / "problem"
    shutil.copytree(source, target)
    shutil.rmtree(target / "initial_programs")
    (target / "initial_programs").mkdir()
    return target


def seed(problem: Path, name: str, code: str, solution: str = '{}') -> None:
    directory = problem / "initial_programs" / name
    directory.mkdir()
    (directory / "main.py").write_text(code, encoding="utf-8")
    (directory / "solution.json").write_text(solution, encoding="utf-8")


def declaration(problem: Path, data: object) -> None:
    (problem / "abstraction.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def test_absent_declaration_preserves_loading(tmp_path: Path) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", "x = 1\n")
    assert load_problem(problem).abstraction_spec is None


@pytest.mark.parametrize("spec", [DIRECT, CONSTRUCTOR])
def test_loads_typed_spec_and_binds_seed(tmp_path: Path, spec: dict) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", "def construct(n):\n    return n\n")
    declaration(problem, spec)
    assert load_problem(problem).abstraction_spec == CandidateAbstractionSpec.from_mapping(spec)


@pytest.mark.parametrize("text", ["[]", "kind: direct_solution\nkind: direct_solution\n", "kind: [", "kind: wrong\n", "kind: direct_solution\ndirect_solution: {path: ../escape}\n"])
def test_bad_declarations_fail(tmp_path: Path, text: str) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", "x = 1\n")
    (problem / "abstraction.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="abstraction.yaml"):
        load_problem(problem)


@pytest.mark.parametrize("dangling", [False, True])
def test_linked_declaration_is_rejected(tmp_path: Path, dangling: bool) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", "x = 1\n")
    target = tmp_path / "target"
    if not dangling:
        target.write_text(yaml.safe_dump(DIRECT), encoding="utf-8")
    try:
        (problem / "abstraction.yaml").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError, match="links are not supported"):
        load_problem(problem)


def test_second_seed_must_match_direct_spec(tmp_path: Path) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "first", "x = 1\n")
    seed(problem, "second", "x = 1\n", "not json")
    declaration(problem, DIRECT)
    with pytest.raises(ValueError, match="JSON"):
        load_problem(problem)


def test_constructor_binding_is_static_and_rejects_missing_function(tmp_path: Path) -> None:
    problem = problem_dir(tmp_path)
    marker = tmp_path / "executed"
    side_effect = f"open({str(marker)!r}, 'w').write('executed')\n"
    seed(problem, "first", side_effect + "def construct(n):\n    return n\n")
    declaration(problem, CONSTRUCTOR)
    assert load_problem(problem).abstraction_spec is not None
    assert not marker.exists()
    (problem / "initial_programs/first/main.py").write_text(side_effect, encoding="utf-8")
    with pytest.raises(ValueError, match="top-level function"):
        load_problem(problem)
    assert not marker.exists()


def test_diagnostic_is_bounded_for_untrusted_fields(tmp_path: Path) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", "x = 1\n")
    declaration(problem, {**DIRECT, "x" * 10000: 1})
    with pytest.raises(ValueError) as caught:
        load_problem(problem)
    assert len(str(caught.value)) < 1024


@pytest.mark.parametrize(
    ("spec", "code", "remove_solution", "message"),
    [
        (DIRECT, "x = 1\n", True, "no text file"),
        (CONSTRUCTOR, "def construct(other):\n    pass\n", False, "parameters"),
    ],
)
def test_missing_or_incompatible_components_are_rejected(
    tmp_path: Path, spec: dict, code: str, remove_solution: bool, message: str
) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", code)
    if remove_solution:
        (problem / "initial_programs/one/solution.json").unlink()
    declaration(problem, spec)
    with pytest.raises(ValueError, match=message):
        load_problem(problem)


def test_non_utf8_declaration_is_rejected(tmp_path: Path) -> None:
    problem = problem_dir(tmp_path)
    seed(problem, "one", "x = 1\n")
    (problem / "abstraction.yaml").write_bytes(b"\xff")
    with pytest.raises(ValueError, match="UTF-8"):
        load_problem(problem)
