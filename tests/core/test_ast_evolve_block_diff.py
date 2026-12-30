"""Offline tests for explicitly targeted Python statement diffs (#667)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from libreevolve.core import loop
from libreevolve.core.candidate import (
    CandidateWorkspace, apply_candidate_mutation, apply_workspace_mutation,
)
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.diff import AstBlockDiagnostic
from libreevolve.core.mutation_mode_selection import (
    failure_selected_mutation_mode, select_mutation_mode,
)
from libreevolve.core.prompt import PromptSampler
from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

MODE = "ast_evolve_block_diff"
CODE = """def solve():
    fixed = 7
    # EVOLVE-BLOCK-START left
    x = 1
    # EVOLVE-BLOCK-END
    # EVOLVE-BLOCK-START right
    x = 1
    y = 3
    # EVOLVE-BLOCK-END
    return x + y
"""


def _hunk(search: str, replacement: str) -> str:
    return f"<<<SEARCH\n{search}\n===\n{replacement}\n>>>REPLACE"


def _block(name: str, *hunks: str) -> str:
    return f"<<<BLOCK {name}\n" + "\n".join(hunks) + "\n>>>BLOCK"


PATCH = _block("left", _hunk("x = 1", "x = 2"))


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_exact_target_disambiguates_siblings_and_preserves_fixed_text(newline: str):
    code = CODE.replace("\n", newline)
    payload = _block("left", _hunk("x = 1", "t = 1\n    x = t"), _hunk("t = 1", "t = 2"))
    expected = code.replace("x = 1", f"t = 2{newline}    x = t", 1)
    assert apply_candidate_mutation(code, payload, MODE) == (expected, None)


def test_unnamed_region_and_canonical_hunks():
    code = CODE.replace("-START left", "-START")
    patch = _block("block_0", "<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE")
    assert apply_candidate_mutation(code, patch, MODE) == (code.replace("x = 1", "x = 2", 1), None)


@pytest.mark.parametrize(("payload", "error"), [
    (_hunk("x = 1", "x = 2"), "missing_block_sections"),
    (_block("missing", _hunk("x = 1", "x = 2")), "malformed_block_sections:unknown_name"),
    (PATCH + "\n" + PATCH, "malformed_block_sections:duplicate_name"),
    (PATCH + "\n" + PATCH.replace("left", "right"), "ast_block_requires_one_target"),
    (PATCH + "\ntrailing", "malformed_block_sections:unconsumed_text"),
    (_block("left", "x = 2"), "no_diff_blocks"),
    (_block("left", _hunk("fixed = 7", "fixed = 0")), "search_not_found"),
    (_block("left", _hunk("x = 1", "x = 2"), _hunk("y = 3", "y = 4")), "search_not_found"),
    (_block("left", _hunk("x = 1", "x = 2\n    # EVOLVE-BLOCK-END")),
     "skeleton_violation:evolve_markers_broken"),
])
def test_declaration_and_scope_failures_are_atomic(payload: str, error: str):
    assert apply_candidate_mutation(CODE, payload, MODE) == (CODE, error)


@pytest.mark.parametrize("initial", ["111", "1"])
def test_overlapping_search_spans_reject_the_entire_patch(initial: str) -> None:
    code = CODE.replace("x = 1", f"x = {initial}", 1)
    hunks = [] if initial == "111" else [_hunk("x = 1", "x = 111")]
    payload = _block("left", *hunks, _hunk("11", "22"))
    assert apply_candidate_mutation(code, payload, MODE) == (code, "ambiguous_search_match")


def test_off_target_search_reports_original_coordinates_after_earlier_hunks():
    payload = _block("left", _hunk("x = 1", "x = 2\n    z = 1"), _hunk("y = 3", "y = 4"))
    diagnostics: list[AstBlockDiagnostic] = []
    assert apply_candidate_mutation(CODE, payload, MODE, ast_diagnostics=diagnostics) == (
        CODE, "search_not_found"
    )
    assert diagnostics == [AstBlockDiagnostic("search_outside_target", "parent", 8, "Assign")]


@pytest.mark.parametrize(("fixed", "search", "node"), [
    ("fixed = 7; pass", "fixed = 7", "Assign"),
    ("label = '東京'; fixed = 7; pass", "fixed = 7", "Assign"),
    ("label = '東京'; pass", "pass", "Pass"),
    ("fixed = 7; pass", "fixed = 7; pass", None),
])
def test_off_target_search_uses_statement_byte_ranges(
    fixed: str, search: str, node: str | None
) -> None:
    code = f"{fixed}\r\n# EVOLVE-BLOCK-START left\r\nx = 1\r\n# EVOLVE-BLOCK-END\r\n"
    diagnostics: list[AstBlockDiagnostic] = []
    payload = _block("left", _hunk(search, "x = 2"))
    assert apply_candidate_mutation(code, payload, MODE, ast_diagnostics=diagnostics) == (
        code, "search_not_found"
    )
    assert diagnostics == [AstBlockDiagnostic("search_outside_target", "parent", 1, node)]


def test_requires_real_python_markers_and_valid_parent():
    fake = 's = """\n# EVOLVE-BLOCK-START left\nx = 1\n# EVOLVE-BLOCK-END\n"""\n'
    assert apply_candidate_mutation(fake, PATCH, MODE) == (fake, "ast_block_requires_evolve_blocks")
    assert apply_candidate_mutation(CODE, PATCH, MODE, path="a.txt")[1] == "ast_block_requires_python"
    parent = CODE.replace("fixed = 7", "fixed =")
    diagnostics: list[AstBlockDiagnostic] = []
    assert apply_candidate_mutation(parent, PATCH, MODE, ast_diagnostics=diagnostics) == (
        parent, "ast_block_diff:syntax_error"
    )
    assert diagnostics == [AstBlockDiagnostic("syntax_error", "parent", 2, None)]


@pytest.mark.parametrize(("updated", "reason"), [
    ("    # nothing", "no_statements"),
    ("    x = 2\ny = 4", "multiple_suites"),
])
def test_target_must_remain_one_nonempty_suite(updated: str, reason: str):
    code = "def f():\n    pass\n    # EVOLVE-BLOCK-START left\n    x = 1\n    # EVOLVE-BLOCK-END\n"
    payload = _block("left", _hunk("    x = 1", updated))
    assert apply_candidate_mutation(code, payload, MODE) == (code, f"ast_block_diff:{reason}")


def test_partial_expression_is_not_a_statement_region():
    code = "result = (\n# EVOLVE-BLOCK-START term\n    10\n# EVOLVE-BLOCK-END\n)\n"
    diagnostics: list[AstBlockDiagnostic] = []
    payload = _block("term", _hunk("10", "20"))
    assert apply_candidate_mutation(code, payload, MODE, ast_diagnostics=diagnostics) == (
        code, "ast_block_diff:partial_statement"
    )
    assert diagnostics == [AstBlockDiagnostic("partial_statement", "parent", 3, "Constant")]


@pytest.mark.parametrize(("prefix", "body", "payload"), [
    ("fixed = (\n    10", ")\nx = 1", PATCH),
    ("fixed = (\n    10", "); x = 1", PATCH),
    ("fixed = (\n    'a'", "    'b'\n)\nx = 1", _block("left", _hunk("'b'", '"b"'))),
    ("if True:\n    pass", "else: x = 1", PATCH),
    ("if True:\n    pass", "elif flag:\n    x = 1", PATCH),
])
def test_partial_prefix_before_complete_siblings_is_rejected(
    prefix: str, body: str, payload: str
) -> None:
    code = f"{prefix}\n# EVOLVE-BLOCK-START left\n{body}\n# EVOLVE-BLOCK-END\n"
    diagnostics: list[AstBlockDiagnostic] = []
    assert apply_candidate_mutation(code, payload, MODE, ast_diagnostics=diagnostics) == (
        code, "ast_block_diff:partial_statement"
    )
    assert diagnostics[0].source == "parent" and diagnostics[0].line == 4


def test_clause_header_after_complete_siblings_is_rejected() -> None:
    code = "if True:\n# EVOLVE-BLOCK-START left\n    x = 1\nelse:\n# EVOLVE-BLOCK-END\n    pass\n"
    diagnostics: list[AstBlockDiagnostic] = []
    assert apply_candidate_mutation(code, PATCH, MODE, ast_diagnostics=diagnostics) == (
        code, "ast_block_diff:partial_statement"
    )
    assert diagnostics == [AstBlockDiagnostic("partial_statement", "parent", 4, None)]


@pytest.mark.parametrize("header", ["else", "elif flag"])
def test_new_clause_header_is_rejected_before_comparing_skeletons(header: str) -> None:
    code = "if True:\n    pass\n# EVOLVE-BLOCK-START left\nx = 1\n# EVOLVE-BLOCK-END\n"
    payload = _block("left", _hunk("x = 1", f"{header}: x = 2"))
    diagnostics: list[AstBlockDiagnostic] = []
    assert apply_candidate_mutation(code, payload, MODE, ast_diagnostics=diagnostics) == (
        code, "ast_block_diff:partial_statement"
    )
    assert diagnostics[0].source == "candidate" and diagnostics[0].line == 4


def test_complete_if_chain_inside_else_suite_is_allowed() -> None:
    code = (
        "if outer: pass\nelse:\n    # EVOLVE-BLOCK-START left\n"
        "    if flag: pass\n    elif other: x = 1\n    # EVOLVE-BLOCK-END\n"
    )
    assert apply_candidate_mutation(code, PATCH, MODE) == (code.replace("x = 1", "x = 2"), None)


def test_comments_and_blank_lines_around_complete_statements_are_allowed() -> None:
    code = (
        "# EVOLVE-BLOCK-START left\n# before\n\n@decorator\ndef f():\n    pass\n"
        "x = 1; label = 'é'  # after\n\n# EVOLVE-BLOCK-END\n"
    )
    assert apply_candidate_mutation(code, PATCH, MODE) == (code.replace("x = 1", "x = 2"), None)


def test_rejects_structural_escape_even_with_byte_identical_skeleton():
    code = "def f():\n    pass\n    # EVOLVE-BLOCK-START left\n    x = 1\n    # EVOLVE-BLOCK-END\n"
    payload = _block("left", _hunk("    x = 1", "x = 2"))
    assert apply_candidate_mutation(code, payload, MODE) == (code, "ast_block_diff:changed_enclosing_ast")
    # A new decorator cannot attach to the untouched function after the marker.
    code = "# EVOLVE-BLOCK-START left\nx = 1\n# EVOLVE-BLOCK-END\ndef g(): pass\n"
    diagnostics: list[AstBlockDiagnostic] = []
    payload = _block("left", _hunk("x = 1", "x = 2\n@decorator"))
    assert apply_candidate_mutation(code, payload, MODE, ast_diagnostics=diagnostics)[1] == (
        "ast_block_diff:partial_statement"
    )
    assert diagnostics == [AstBlockDiagnostic("partial_statement", "candidate", 3, "Name")]


@pytest.mark.parametrize("header", ["CREATE new.py", "DELETE other.py", "MOVE other.py -> new.py",
                                    "PRIMARY other.py", "STATIC icon.bin", "new.py"])
def test_file_commands_cannot_bypass_targets(header: str):
    parent = CandidateWorkspace({"main.py": CODE, "other.py": "z = 1\n"}, "main.py")
    payload = f"<<<FILE main.py\n{PATCH}\n>>>FILE\n<<<FILE {header}\n>>>FILE"
    child, error = apply_workspace_mutation(parent, payload, MODE)
    assert child is parent and error == "ast_block_requires_existing_file_edit"


def test_workspace_edits_roll_back_together():
    parent = CandidateWorkspace({"main.py": CODE, "other.py": CODE}, "main.py")
    first = f"<<<FILE main.py\n{PATCH}\n>>>FILE"
    child, error = apply_workspace_mutation(parent, first, MODE)
    assert error is None and child.files["other.py"] == CODE and child.code != CODE
    second = f"<<<FILE other.py\n{PATCH.replace('x = 2', 'x =')}\n>>>FILE"
    child, error = apply_workspace_mutation(parent, first + "\n" + second, MODE)
    assert child is parent and error == "other.py:ast_block_diff:syntax_error"


@pytest.fixture
def problem(tmp_path: Path) -> Problem:
    validator = tmp_path / "validate.py"
    validator.write_text("def evaluate(code):\n    return {'score': 0.5, 'is_valid': True}\n", encoding="utf-8")
    return Problem(
        name="target", task_description="Improve solve().",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0), validate_path=validator,
        initial_programs=[CODE], problem_dir=tmp_path,
    )


def test_selection_prompt_and_holdout_guard(problem: Problem):
    config = Config(mutation_mode=MODE)
    parent = Program(id="parent", code=CODE)
    mode, record = select_mutation_mode(config, parent.workspace(), parent.id, [])
    assert mode == record["selected_mode"] == record["operator_family"] == MODE
    assert failure_selected_mutation_mode({"mutation_mode_selection": record}) == MODE
    with pytest.raises(ConfigError):
        Config(mutation_mode="adaptive", adaptive_mutation_task_preference=MODE)
    prompt = PromptSampler().build(parent, [], problem, "", mutation_mode=mode)
    assert "<<<BLOCK name" in prompt and "<<<SEARCH" in prompt and "<<<FILE DELETE" not in prompt
    guard = HoldoutLeakGuard.from_partition(None, labels=["ast_evolve_block_diff"])
    with pytest.raises(PromptLeakError):
        PromptSampler(holdout_guard=guard).build(parent, [], problem, "", mutation_mode=mode)


@pytest.mark.parametrize("invalid", [False, True])
def test_offline_loop_persists_selection_and_failure_coordinates(
    tmp_path: Path, problem: Problem, invalid: bool
):
    class Scripted:
        name = "fixture"
        provider_response_metadata: dict = {}

        def generate(self, prompt: str, **kwargs: object) -> str:
            assert "<<<BLOCK name" in prompt
            return PATCH.replace("x = 2", "x =") if invalid else PATCH

    config = Config(mutation_mode=MODE, max_generations=1, problem_name="target",
                    log_dir=str(tmp_path / "runs"))
    with patch.object(loop, "build_llm", return_value=LLMEnsemble([Scripted()], max_call_attempts=1)):
        loop.evolve(problem, config)
    run = tmp_path / "runs" / "target"
    candidate = json.loads((run / "history.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    selection = candidate["metadata"]["mutation_mode_selection"]
    assert selection["operator_family"] == selection["effective_mode"] == MODE
    assert selection["selection_reason"] == "configured_run_wide_mode"
    if invalid:
        assert selection["ast_diagnostic"] == {
            "reason": "syntax_error", "source": "candidate", "line": 4, "node": None,
        }
        failure = json.loads((run / "failure_history.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        assert failure["mutation_mode_selection"] == selection
    else:
        assert "ast_diagnostic" not in selection
        assert candidate["fitness"] == 0.5
