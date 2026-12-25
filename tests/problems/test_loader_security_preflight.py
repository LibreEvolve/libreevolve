"""Load-time security preflight of ``load_problem`` (issue #657).

Every test is offline: problems are small local fixtures copied from the
shipped ``hello_world`` example, and nothing is evaluated or sent to a model.
Fake credentials are assembled at runtime so no literal is committed.
"""

from __future__ import annotations

import logging
import os
import pickle
import shutil
import unicodedata
from pathlib import Path

import pytest

import libreevolve
from libreevolve.problems.loader import (
    ProblemLoadError,
    ProblemLoadReason,
    _preflight_seed_paths,
    load_problem,
    preflight_problem_security,
)

PACKAGE_ROOT = Path(libreevolve.__file__).resolve().parent
HELLO_WORLD = PACKAGE_ROOT / "problems" / "examples" / "hello_world"
SHIPPED_PROBLEMS = sorted(
    path.parent
    for path in PACKAGE_ROOT.rglob("task_description.txt")
    if "__pycache__" not in path.parts
)

# Assembled at runtime: a provider-prefixed token the redaction grammar matches.
FAKE_PROVIDER_TOKEN = "sk" + "-" + "proj" + "-" + "Q7" * 12


def _problem(tmp_path: Path, task: str | None = None) -> Path:
    problem = tmp_path / "problem"
    shutil.copytree(HELLO_WORLD, problem)
    if task is not None:
        (problem / "task_description.txt").write_bytes(task.encode("utf-8"))
    return problem


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks cannot be created here: {exc}")


def _load_error(problem: Path) -> ProblemLoadError:
    with pytest.raises(ProblemLoadError) as caught:
        load_problem(problem)
    return caught.value


def test_baseline_fixture_loads(tmp_path: Path) -> None:
    problem = load_problem(_problem(tmp_path))
    assert problem.initial_programs


@pytest.mark.parametrize("problem_dir", SHIPPED_PROBLEMS, ids=lambda p: p.name)
def test_every_shipped_problem_passes_preflight_and_loads(problem_dir: Path) -> None:
    loaded = load_problem(problem_dir)
    assert loaded.name == problem_dir.name


def test_shipped_problem_discovery_is_not_empty() -> None:
    assert len(SHIPPED_PROBLEMS) >= 10


def test_symlink_inside_context_is_rejected(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    (problem / "context").mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("public notes\n", encoding="utf-8")
    _symlink_or_skip(problem / "context" / "notes.md", outside)

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.LINK
    assert error.path == "context/notes.md"
    assert error.kind == "link"


def test_symlink_inside_initial_programs_is_rejected(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    outside = tmp_path / "outside_seed.py"
    outside.write_text("print('hi')\n", encoding="utf-8")
    _symlink_or_skip(problem / "initial_programs" / "linked.py", outside)

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.LINK
    assert error.path == "initial_programs/linked.py"


def test_nested_directory_symlink_is_rejected_without_traversal(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "cases.json").write_text("{}", encoding="utf-8")
    (problem / "held_out").mkdir()
    (problem / "held_out" / "real.json").write_text('{"x": 1}', encoding="utf-8")
    _symlink_or_skip(problem / "held_out" / "linked_dir", outside, directory=True)

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.LINK
    assert error.path == "held_out/linked_dir"


def test_api_key_literal_in_task_description_is_rejected_without_echo(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    task = f"Write a greeting program.\nUse the key {FAKE_PROVIDER_TOKEN} for nothing.\n"
    problem = _problem(tmp_path, task)

    with caplog.at_level(logging.DEBUG):
        error = _load_error(problem)

    assert error.reason is ProblemLoadReason.CREDENTIAL_LITERAL
    assert error.path == "task_description.txt"
    assert error.kind == "provider_token_prefix"
    assert error.line == 2
    rendered = [str(error), repr(error), error.message, str(error.to_record())]
    for text in rendered:
        assert FAKE_PROVIDER_TOKEN not in text
    assert FAKE_PROVIDER_TOKEN not in caplog.text
    restored = pickle.loads(pickle.dumps(error))
    assert isinstance(restored, ProblemLoadError)
    assert restored.to_record() == error.to_record()
    assert FAKE_PROVIDER_TOKEN not in str(restored)


def test_credential_assignment_in_context_is_rejected(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    (problem / "context").mkdir()
    fake_value = "hunter" + "2" * 6
    (problem / "context" / "notes.md").write_text(
        f"# Notes\n\npassword = {fake_value}\n", encoding="utf-8"
    )

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.CREDENTIAL_LITERAL
    assert error.path == "context/notes.md"
    assert error.kind == "secret_assignment"
    assert error.line == 3
    assert fake_value not in str(error)
    assert fake_value not in repr(error)


def test_already_redacted_credential_placeholder_loads(tmp_path: Path) -> None:
    task = "Write a greeting program.\nExample config: api_key: [REDACTED]\n"
    problem = load_problem(_problem(tmp_path, task))
    assert "[REDACTED]" in problem.task_description


def test_held_out_filename_mention_is_rejected(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    (problem / "held_out").mkdir()
    (problem / "held_out" / "final_cases.json").write_text('{"cases": [3]}', encoding="utf-8")
    (problem / "task_description.txt").write_text(
        "Write a greeting program.\nIt will be graded on final_cases.json.\n",
        encoding="utf-8",
    )

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.HELD_OUT_REFERENCE
    assert error.kind == "held_out_filename"
    assert error.path == "task_description.txt"
    assert error.line == 2


def test_held_out_path_mention_is_rejected_even_without_partition(tmp_path: Path) -> None:
    task = "Write a greeting program.\nDo not read held_out\\cases.json.\n"
    error = _load_error(_problem(tmp_path, task))
    assert error.reason is ProblemLoadReason.HELD_OUT_REFERENCE
    assert error.kind == "held_out_path"
    assert error.line == 2


def test_held_out_reference_in_context_is_rejected(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    (problem / "held_out").mkdir()
    (problem / "held_out" / "answers.txt").write_text("42\n", encoding="utf-8")
    (problem / "context").mkdir()
    (problem / "context" / "hint.md").write_text("See answers.txt.\n", encoding="utf-8")

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.HELD_OUT_REFERENCE
    assert error.path == "context/hint.md"


def test_unrelated_filename_prefix_is_not_a_held_out_reference(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    (problem / "held_out").mkdir()
    (problem / "held_out" / "cases.json").write_text('{"cases": [7]}', encoding="utf-8")
    (problem / "task_description.txt").write_text(
        "Write a greeting program.\nPublic tests live in public_cases.json and cases.json.bak.\n",
        encoding="utf-8",
    )
    assert load_problem(problem).held_out is not None


def test_non_normalized_initial_program_path_is_rejected(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    decomposed = unicodedata.normalize("NFD", "café.py")
    (problem / "initial_programs" / decomposed).write_text("x = 1\n", encoding="utf-8")
    listed = {entry.name for entry in (problem / "initial_programs").iterdir()}
    if decomposed not in listed:
        pytest.skip("filesystem rewrites Unicode normalization of file names")

    error = _load_error(problem)

    assert error.reason is ProblemLoadReason.NONCANONICAL_SEED_PATH
    assert error.kind == "candidate_path"


@pytest.mark.parametrize(
    "rel",
    [
        "initial_programs/" + unicodedata.normalize("NFD", "café.py"),
        "initial_programs/con.py",
        "initial_programs/seed.py.",
        "initial_programs/bad:name.py",
        "initial_programs/pkg/ lead.py",
    ],
)
def test_seed_path_conformance_rule(rel: str) -> None:
    with pytest.raises(ProblemLoadError) as caught:
        _preflight_seed_paths([rel])
    assert caught.value.reason is ProblemLoadReason.NONCANONICAL_SEED_PATH


def test_seed_path_conformance_skips_entries_the_seed_loader_ignores() -> None:
    _preflight_seed_paths(
        [
            "initial_programs/seed.py",
            "initial_programs/pkg/module.py",
            "initial_programs/.DS_Store",
            "initial_programs/__pycache__/seed.cpython-312.pyc",
            "initial_programs/seed_policy.yaml",
        ]
    )


def test_crlf_task_description_loads_and_reports_line_numbers(tmp_path: Path) -> None:
    benign = "Write a greeting program.\r\nPrint hello.\r\n"
    assert load_problem(_problem(tmp_path, benign)).task_description

    leaky = f"Line one.\r\nLine two.\r\ntoken: {FAKE_PROVIDER_TOKEN}\r\n"
    other = tmp_path / "second"
    other.mkdir()
    error = _load_error(_problem(other, leaky))
    assert error.reason is ProblemLoadReason.CREDENTIAL_LITERAL
    assert error.line == 3
    assert FAKE_PROVIDER_TOKEN not in str(error)


def test_preflight_is_callable_directly_on_a_problem_dir(tmp_path: Path) -> None:
    problem = _problem(tmp_path)
    preflight_problem_security(problem, "A safe task.")
    with pytest.raises(ProblemLoadError):
        preflight_problem_security(problem, "Read held_out/x.json")


def test_problem_load_error_is_a_value_error() -> None:
    error = ProblemLoadError(ProblemLoadReason.LINK, "context/a", "msg", kind="link")
    assert isinstance(error, ValueError)
    assert error.to_record() == {
        "reason": "problem_link",
        "path": "context/a",
        "kind": "link",
        "line": None,
    }
