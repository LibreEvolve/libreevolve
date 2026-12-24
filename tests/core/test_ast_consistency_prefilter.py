"""Offline tests for the static mutation-consistency prefilter (issue #363)."""

from __future__ import annotations

import json
import os
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.consistency_check import (
    CONSISTENCY_REJECTION_PENALTY,
    MUTATION_CONSISTENCY_SCHEMA,
    ConsistencyCheckPolicy,
    check_workspace_consistency,
    consistency_rejection_result,
)
from libreevolve.core.loop import evolve
from libreevolve.problems.loader import Problem


def _ws(files: dict[str, str], primary: str = "main.py") -> CandidateWorkspace:
    return CandidateWorkspace(
        files={path: textwrap.dedent(text) for path, text in files.items()},
        primary_file=primary,
    )


def _kinds(report) -> list[tuple[str, str, str]]:
    return [(item.kind, item.severity, item.path) for item in report.diagnostics]


VALID_FILES = {
    "main.py": """
        import json
        import numpy  # external: never judged
        from pkg import solve, helpers
        from pkg.helpers import Helper as H
        import pkg.helpers
        from pkg.sub.deep import VALUE

        def run():
            return solve(json.dumps(VALUE)), H, helpers, pkg
    """,
    "pkg/__init__.py": """
        from .helpers import solve
        from . import helpers
        __all__ = ["solve", "helpers", "sub"]
    """,
    "pkg/helpers.py": """
        class Helper:
            pass

        def solve(x):
            return x
    """,
    "pkg/sub/deep.py": "VALUE = 3\n",
}


def test_valid_multi_file_workspace_passes():
    report = check_workspace_consistency(_ws(VALID_FILES))
    assert report.status == "passed"
    assert report.diagnostics == ()
    assert report.rejects is False
    assert report.checked_files == (
        "main.py",
        "pkg/__init__.py",
        "pkg/helpers.py",
        "pkg/sub/deep.py",
    )


def test_syntax_error_is_typed_with_location():
    report = check_workspace_consistency(
        _ws({"main.py": "from helper import f\n", "helper.py": "def f(:\n    pass\n"})
    )
    assert report.status == "failed" and report.rejects
    [diag] = report.diagnostics
    assert (diag.kind, diag.severity, diag.path) == ("syntax_error", "error", "helper.py")
    assert isinstance(diag.line, int) and diag.line >= 1
    assert diag.message.startswith("SyntaxError")
    # The broken module's symbols are not judged a second time.
    assert "undefined_exported_symbol" not in {d.kind for d in report.diagnostics}


def test_nul_byte_is_a_syntax_error_on_every_python():
    # CPython 3.11 raises ValueError, 3.12 raises SyntaxError.
    report = check_workspace_consistency(_ws({"main.py": "x = 1\x00\n"}))
    assert _kinds(report) == [("syntax_error", "error", "main.py")]


@pytest.mark.parametrize(
    "source",
    [
        "x = 1\n",
        "def f(:\n",
        "type Alias = int\n",  # valid only on 3.12+
        "x = f'{\"a\"}'\n",
        "x = f'{'a'}'\n",  # PEP 701: valid only on 3.12+
        "match x:\n    case [a, *rest]:\n        pass\n",
        "s = 'unterminated\n",
    ],
)
def test_syntax_verdict_matches_host_compile(source):
    try:
        compile(source, "main.py", "exec")
        compiles = True
    except SyntaxError:
        compiles = False
    report = check_workspace_consistency(_ws({"main.py": source}))
    assert (report.status == "passed") is compiles


def test_rename_breaks_relative_import_with_suggestion():
    parent = _ws(
        {
            "main.py": "from pkg.runner import run\n",
            "pkg/__init__.py": "",
            "pkg/runner.py": "from .helpers import solve\n\ndef run():\n    return solve()\n",
            "pkg/helpers.py": "def solve():\n    return 1\n",
        }
    )
    assert check_workspace_consistency(parent).status == "passed"
    files = dict(parent.files)
    files["pkg/helper.py"] = files.pop("pkg/helpers.py")
    child = CandidateWorkspace(files=files, primary_file="main.py")

    report = check_workspace_consistency(child, parent=parent)
    assert report.rejects
    [diag] = report.diagnostics
    assert diag.kind == "missing_relative_import"
    assert diag.path == "pkg/runner.py" and diag.line == 1
    assert diag.module == ".helpers"
    assert diag.suggestion == ".helper"
    assert report.error_summary() == (
        "mutation_consistency: pkg/runner.py:1: missing_relative_import: "
        "relative import '.helpers' does not resolve to a workspace module "
        "(did you mean '.helper'?)"
    )


def test_move_breaks_absolute_import_only_detected_against_parent():
    parent = _ws({"main.py": "import helpers\nhelpers.go()\n", "helpers.py": "def go():\n    pass\n"})
    child = _ws(
        {"main.py": "import helpers\nhelpers.go()\n", "lib/helpers.py": "def go():\n    pass\n"}
    )
    # Without the parent the name is indistinguishable from an external module.
    assert check_workspace_consistency(child).status == "passed"
    report = check_workspace_consistency(child, parent=parent)
    assert _kinds(report) == [("missing_workspace_module", "error", "main.py")]
    assert report.diagnostics[0].module == "helpers"


def test_missing_submodule_of_workspace_package():
    report = check_workspace_consistency(
        _ws({"main.py": "import pkg.gone\n", "pkg/__init__.py": "", "pkg/here.py": ""})
    )
    [diag] = report.diagnostics
    assert (diag.kind, diag.module, diag.suggestion) == ("missing_workspace_module", "pkg.gone", None)


def test_renamed_symbol_is_undefined_export_with_suggestion():
    report = check_workspace_consistency(
        _ws(
            {
                "main.py": "from pkg.helpers import solve\n",
                "pkg/__init__.py": "",
                "pkg/helpers.py": "def solve_fast():\n    return 1\n",
            }
        )
    )
    [diag] = report.diagnostics
    assert diag.kind == "undefined_exported_symbol" and diag.severity == "error"
    assert (diag.module, diag.symbol, diag.suggestion) == ("pkg.helpers", "solve", "solve_fast")
    assert "pkg/helpers.py" in diag.message


def test_relative_from_import_of_missing_symbol_in_package_init():
    report = check_workspace_consistency(
        _ws({"pkg/__init__.py": "X = 1\n", "pkg/a.py": "from . import Y\n"}, primary="pkg/a.py")
    )
    [diag] = report.diagnostics
    assert (diag.kind, diag.module, diag.symbol) == ("undefined_exported_symbol", ".", "Y")


def test_namespace_package_missing_submodule():
    report = check_workspace_consistency(
        _ws({"main.py": "from .ns import missing\n", "ns/present.py": ""})
    )
    [diag] = report.diagnostics
    assert diag.kind == "undefined_exported_symbol" and diag.symbol == "missing"


@pytest.mark.parametrize(
    "helpers_source",
    [
        "if True:\n    solve = 1\nelse:\n    solve = 2\n",
        "try:\n    from fastlib import solve\nexcept ImportError:\n    def solve():\n        pass\n",
        "def setup():\n    global solve\n    solve = 1\n",
        "def __getattr__(name):\n    return name\n",
        "from somewhere import *\n",
        "globals()['solve'] = 1\n",
        "for solve in range(2):\n    pass\n",
        "with open(__file__) as solve:\n    pass\n",
        "match 1:\n    case solve:\n        pass\n",
        "import sys\nsys.modules[__name__].solve = 1\n",
    ],
)
def test_dynamic_or_conditional_bindings_are_not_rejected(helpers_source):
    report = check_workspace_consistency(
        _ws({"main.py": "from helpers import solve\n", "helpers.py": helpers_source})
    )
    assert report.status == "passed", report.diagnostics


@pytest.mark.parametrize(
    "main_source",
    [
        "try:\n    from .fast import solve\nexcept ImportError:\n    from .slow import solve\n",
        "try:\n    from .fast import solve\nexcept (ValueError, ModuleNotFoundError):\n    solve = None\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .gone import T\n",
        "import typing\nif typing.TYPE_CHECKING:\n    from .gone import T\n",
    ],
)
def test_guarded_imports_are_not_errors(main_source):
    report = check_workspace_consistency(
        _ws({"main.py": main_source, "slow.py": "def solve():\n    pass\n"})
    )
    assert report.errors == ()
    assert report.status == "passed"


def test_conditional_and_function_imports_are_warnings_only():
    report = check_workspace_consistency(
        _ws(
            {
                "main.py": (
                    "import sys\n"
                    "if sys.version_info < (3, 0):\n"
                    "    from .gone import a\n"
                    "def lazy():\n"
                    "    from .also_gone import b\n"
                    "    return b\n"
                ),
            }
        )
    )
    assert report.status == "passed" and not report.rejects
    assert [(d.kind, d.severity, d.line) for d in report.diagnostics] == [
        ("missing_relative_import", "warning", 3),
        ("missing_relative_import", "warning", 5),
    ]


def test_dunder_all_with_undefined_name_is_a_warning():
    report = check_workspace_consistency(
        _ws({"main.py": "__all__ = ['run', 'runn']\n\ndef run():\n    pass\n"})
    )
    assert report.status == "passed"
    [diag] = report.diagnostics
    assert (diag.kind, diag.severity, diag.symbol, diag.suggestion) == (
        "undefined_exported_symbol",
        "warning",
        "runn",
        "run",
    )


def test_relative_import_beyond_workspace_is_a_warning():
    report = check_workspace_consistency(_ws({"pkg/a.py": "from ... import x\n"}, primary="pkg/a.py"))
    assert _kinds(report) == [("relative_import_beyond_workspace", "warning", "pkg/a.py")]
    assert report.status == "passed"


def test_stdlib_named_workspace_module_is_not_judged():
    report = check_workspace_consistency(
        _ws({"main.py": "from json import missing_thing\nimport json.nope\n", "json/__init__.py": ""})
    )
    assert report.status == "passed"


def test_binary_extension_module_satisfies_imports():
    workspace = CandidateWorkspace(
        files={"main.py": "from fastcore import go\nimport pkg.native\n", "pkg/__init__.py": ""},
        primary_file="main.py",
        static_files=(),
    )
    files = dict(workspace.files)
    report = check_workspace_consistency(workspace)
    assert {d.module for d in report.errors} == {"pkg.native"}
    with_binary = CandidateWorkspace(
        files={**files, "pkg/native.cpython-312-x86_64-linux-gnu.so": b"\x7fELF"},
        primary_file="main.py",
    )
    assert check_workspace_consistency(with_binary).status == "passed"


def test_candidate_code_is_never_executed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LE_PREFILTER_EXECUTED", raising=False)
    payload = (
        "import os\n"
        "os.environ['LE_PREFILTER_EXECUTED'] = '1'\n"
        "open('executed.txt', 'w').close()\n"
        "from helpers import value\n"
    )
    report = check_workspace_consistency(
        _ws({"main.py": payload, "helpers.py": "open('also.txt', 'w').close()\nvalue = 1\n"})
    )
    assert report.status == "passed"
    assert "LE_PREFILTER_EXECUTED" not in os.environ
    assert list(tmp_path.iterdir()) == []


def test_fail_fast_off_records_errors_without_rejecting():
    policy = ConsistencyCheckPolicy(fail_fast=False)
    report = check_workspace_consistency(_ws({"main.py": "from .gone import x\n"}), policy=policy)
    assert report.status == "failed"
    assert report.rejects is False
    assert report.to_record()["rejected"] is False


@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (ConsistencyCheckPolicy(max_files=1), "file_count_exceeded"),
        (ConsistencyCheckPolicy(max_total_chars=10), "total_chars_exceeded"),
        (ConsistencyCheckPolicy(max_file_chars=10), "file_chars_exceeded"),
        (ConsistencyCheckPolicy(max_ast_nodes=3), "ast_node_budget_exceeded"),
    ],
)
def test_bounds_skip_instead_of_rejecting(policy, reason):
    workspace = _ws({"main.py": "from .gone import x\n", "b.py": "y = [1, 2, 3]\n"})
    report = check_workspace_consistency(workspace, policy=policy)
    assert report.status == "skipped"
    assert report.skipped_reason == reason
    assert report.rejects is False


def test_time_budget_skips_with_injected_clock():
    ticks = iter([0.0] + [10.0] * 50)
    report = check_workspace_consistency(
        _ws({"main.py": "x = 1\n"}),
        policy=ConsistencyCheckPolicy(time_budget_sec=1.0),
        clock=lambda: next(ticks),
    )
    assert (report.status, report.skipped_reason) == ("skipped", "time_budget_exceeded")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fail_fast": 1},
        {"max_files": 0},
        {"max_file_chars": True},
        {"max_ast_nodes": 1.5},
        {"time_budget_sec": 0},
        {"time_budget_sec": float("nan")},
        {"time_budget_sec": float("inf")},
    ],
)
def test_policy_validation(kwargs):
    with pytest.raises((TypeError, ValueError)):
        ConsistencyCheckPolicy(**kwargs)


def test_argument_types_are_checked():
    with pytest.raises(TypeError):
        check_workspace_consistency({"main.py": ""})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        check_workspace_consistency(_ws({"main.py": ""}), parent="x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        check_workspace_consistency(_ws({"main.py": ""}), policy={})  # type: ignore[arg-type]


def test_record_is_json_safe_and_truncated():
    files = {"main.py": "".join(f"from .gone{i} import x\n" for i in range(80))}
    report = check_workspace_consistency(_ws(files))
    record = json.loads(json.dumps(report.to_record()))
    assert record["schema"] == MUTATION_CONSISTENCY_SCHEMA
    assert record["error_count"] == 80
    assert len(record["diagnostics"]) == 50 and record["diagnostics_truncated"] is True
    assert report.error_summary().endswith("(+79 more)")


def test_rejection_result_mirrors_syntax_failure_shape():
    workspace = _ws({"main.py": "from .gone import x\n"})
    report = check_workspace_consistency(workspace)
    result = consistency_rejection_result(
        report, workspace, [{"name": "score"}, {"name": "is_valid"}]
    )
    assert result.fitness == CONSISTENCY_REJECTION_PENALTY == -0.2
    assert result.metrics == {"score": -0.2, "is_valid": False}
    assert result.is_valid is False
    assert [stage.name for stage in result.stages] == ["mutation_consistency"]
    assert result.error == report.error_summary()
    assert result.metadata["mutation_consistency"]["status"] == "failed"
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["schema"] == "cascade_exit_v1"
    assert exit_record["category"] == "invalid"
    assert exit_record["code"] == "mutation_consistency_rejected"
    assert exit_record["stage"] == "mutation_consistency"
    assert exit_record["configured_stages_run"] == 0
    passed = check_workspace_consistency(_ws({"main.py": "x = 1\n"}))
    with pytest.raises(ValueError):
        consistency_rejection_result(passed, workspace, [])


# -- evolve() integration -------------------------------------------------------


SEED_FILES = {
    "main.py": "from pkg.runner import run\nx=1\n",
    "pkg/__init__.py": "",
    "pkg/runner.py": "from .helpers import solve\n\ndef run():\n    return solve()\n",
    "pkg/helpers.py": "def solve():\n    return 1\n",
}
DIFF = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"


class _FakeLLM:
    def __init__(self):
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self.namespace = "fake"
        self.rewards: list[float] = []

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        sequence = len(self.call_history) + 1
        call = {
            "id": f"{self.namespace}:call:{sequence}",
            "sequence_id": sequence,
            "role": role,
            "backend_idx": 0,
            "status": "ok",
            "prompt_chars": len(prompt),
            "output_chars": len(DIFF),
        }
        self.call_history.append(call)
        self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return DIFF, 0

    def record_reward(self, idx, reward, call_id=None):
        self.rewards.append(reward)
        return {"record_type": "reward", "call_id": call_id, "backend_idx": idx,
                "reward": reward, "reward_raw": reward, "rewarded": True}


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    score = 1.0 if 'x=2' in code else 0.25\n"
        "    return {'score': score, 'is_valid': True}\n",
        encoding="utf-8",
    )
    seed = CandidateWorkspace(files=dict(SEED_FILES), primary_file="main.py")
    return Problem(
        name="consistency",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=[SEED_FILES["main.py"]],
        initial_workspaces=[seed],
        problem_dir=problem_dir,
    )


def _broken_rename(workspace, payload, selection):
    """Apply the diff, then rename pkg/helpers.py -> pkg/helper.py (breaking runner)."""
    child, error, selection = _REAL_APPLY(workspace, payload, selection)
    files = dict(child.files)
    files["pkg/helper.py"] = files.pop("pkg/helpers.py")
    return CandidateWorkspace(files=files, primary_file=child.primary_file), error, selection


_REAL_APPLY = loop_module._apply_selected_workspace_mutation


def _run(tmp_path: Path, name: str, *, policy, mutate=_broken_rename):
    config = Config(
        max_generations=1,
        mutation_mode="diff",
        log_dir=str(tmp_path / "runs"),
        problem_name=name,
    )
    real_evaluate = loop_module.CascadeEvaluator.evaluate
    evaluated: list[list[str]] = []

    def counting_evaluate(self, workspace, *args, **kwargs):
        evaluated.append(sorted(workspace.files))
        return real_evaluate(self, workspace, *args, **kwargs)

    with (
        patch.object(loop_module, "build_llm", return_value=_FakeLLM()),
        patch.object(loop_module.CascadeEvaluator, "evaluate", counting_evaluate),
        patch.object(loop_module, "_apply_selected_workspace_mutation", mutate),
    ):
        evolve(_problem(tmp_path), config, consistency_check=policy)
    run_dir = tmp_path / "runs" / name
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    return run_dir, history, evaluated


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_evolve_fail_fast_rejects_broken_rename_before_evaluation(tmp_path):
    run_dir, history, evaluated = _run(tmp_path, "fail_fast", policy=ConsistencyCheckPolicy())

    # Only the seed reached the evaluator; the broken child never did.
    assert evaluated == [sorted(SEED_FILES)]
    candidate = history[-1]
    assert candidate["metadata"]["candidate_type"] == "generated"
    assert candidate["fitness"] == -0.2
    consistency = candidate["metadata"]["mutation_consistency"]
    assert consistency["schema"] == MUTATION_CONSISTENCY_SCHEMA
    assert consistency["rejected"] is True
    [diag] = consistency["diagnostics"]
    assert diag["kind"] == "missing_relative_import"
    assert diag["path"] == "pkg/runner.py"
    assert diag["suggestion"] == ".helper"
    assert candidate["evaluation"]["stages"][0]["name"] == "mutation_consistency"
    # Acceptance (#576 follow-up): the statically rejected row carries a
    # cascade exit with the same fields as a real evaluator exit (the seed's).
    cascade_exit = candidate["evaluation"]["metadata"]["cascade_exit"]
    assert cascade_exit["code"] == "mutation_consistency_rejected"
    assert cascade_exit["category"] == "invalid"
    assert cascade_exit["stage"] == "mutation_consistency"
    assert cascade_exit["configured_stages_run"] == 0
    seed_exit = history[0]["evaluation"]["metadata"]["cascade_exit"]
    assert set(cascade_exit) == set(seed_exit)
    assert cascade_exit["schema"] == seed_exit["schema"]
    cache = candidate["metadata"]["evaluation_cache"]
    assert cache["status"] == "bypassed"
    assert cache["reason"] == "mutation_consistency_rejected"

    # Actionable feedback reaches failure memory.
    failures = _jsonl(run_dir / "failure_history.jsonl")
    assert any(
        row["program_id"] == candidate["id"]
        and "missing_relative_import" in (row["error"] or "")
        and ".helper" in row["error"]
        for row in failures
    )
    runtime = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]
    assert runtime["status"] == "completed"
    assert runtime["consumed"]["candidate_evaluations"] == 0


def test_evolve_without_policy_is_unchanged(tmp_path):
    _, history, evaluated = _run(tmp_path, "default", policy=None)
    assert len(evaluated) == 2  # seed and child both evaluated
    assert "mutation_consistency" not in history[-1]["metadata"]


def test_evolve_record_only_mode_still_evaluates(tmp_path):
    _, history, evaluated = _run(
        tmp_path, "record_only", policy=ConsistencyCheckPolicy(fail_fast=False)
    )
    assert len(evaluated) == 2
    consistency = history[-1]["metadata"]["mutation_consistency"]
    assert consistency["status"] == "failed" and consistency["rejected"] is False


def test_evolve_valid_child_passes_prefilter(tmp_path):
    _, history, evaluated = _run(
        tmp_path, "valid", policy=ConsistencyCheckPolicy(), mutate=_REAL_APPLY
    )
    assert len(evaluated) == 2
    candidate = history[-1]
    assert candidate["fitness"] == 1.0
    assert candidate["metadata"]["mutation_consistency"]["status"] == "passed"


def test_evolve_rejects_non_policy_argument(tmp_path):
    config = Config(max_generations=1, log_dir=str(tmp_path / "runs"), problem_name="bad")
    with pytest.raises(TypeError, match="consistency_check"):
        evolve(_problem(tmp_path), config, consistency_check=True)  # type: ignore[arg-type]
