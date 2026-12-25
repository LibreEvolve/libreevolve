"""Edit-taxonomy classifier and trajectory analyzer (#360).

The end-to-end run drives the real ``evolve`` loop with a scripted
in-process LLM, so it makes no model request.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from libreevolve.tools import evotrace
from libreevolve.tools.evotrace import (
    ALGORITHMIC_REFINEMENT,
    BUGFIX,
    CHILD_SYNTAX_ERROR,
    CONSTANT_RETUNING,
    COSMETIC,
    DEAD_CODE_CHURN,
    EDIT_CLASSES,
    EVOTRACE_EDGE_SCHEMA,
    EVOTRACE_REPORT_SCHEMA,
    EvoTraceError,
    HYPERPARAMETER_TWEAK,
    MISSING_PARENT,
    MISSING_SOURCE,
    NO_CHANGE,
    NON_PYTHON_CHANGE,
    PARENT_AND_CHILD_SYNTAX_ERROR,
    REFACTOR,
    REVERSION,
    STRUCTURAL_REWRITE,
    UNCLASSIFIABLE,
    analyze_history_rows,
    analyze_run,
    classify_edit,
    write_outputs,
)

REPO = Path(__file__).resolve().parents[2]

PARENT = '''\
"""Score a list."""
SCALE = 2.0


def helper(values):
    return [v * SCALE for v in values]


def solve(values, alpha=0.5):
    total = 0
    for v in helper(values):
        total += v * 3
    return total * alpha
'''


def _cls(parent, child, **kwargs):
    return classify_edit(parent, child, **kwargs)


# ------------------------------------------------------------ the 9 classes


def test_nine_classes_are_declared_once():
    assert len(EDIT_CLASSES) == 9
    assert len(set(EDIT_CLASSES)) == 9
    assert UNCLASSIFIABLE not in EDIT_CLASSES


def test_structural_rewrite():
    child = '''\
import heapq


def solve(values, alpha=0.5):
    heap = [-v for v in values]
    heapq.heapify(heap)
    best = 0
    while heap:
        best = max(best, -heapq.heappop(heap))
    return best * alpha
'''
    result = _cls(PARENT, child)
    assert result.edit_class == STRUCTURAL_REWRITE
    assert result.features.changed_line_ratio_bp >= evotrace.STRUCTURAL_LINE_RATIO_BP


def test_algorithmic_refinement():
    child = PARENT.replace("        total += v * 3\n", "        if v > 0:\n            total += v * 3\n")
    result = _cls(PARENT, child)
    assert result.edit_class == ALGORITHMIC_REFINEMENT
    assert result.features.lines_added == 2
    assert result.features.lines_deleted == 1


def test_constant_retuning_inline_literal():
    result = _cls(PARENT, PARENT.replace("v * 3", "v * 4"))
    assert result.edit_class == CONSTANT_RETUNING
    assert result.features.constants_changed == 1


def test_constant_retuning_sign_flip_is_a_literal_change():
    result = _cls(PARENT, PARENT.replace("v * 3", "v * -3"))
    assert result.edit_class == CONSTANT_RETUNING


def test_hyperparameter_tweak_named_settings():
    for child in (
        PARENT.replace("SCALE = 2.0", "SCALE = 2.5"),
        PARENT.replace("alpha=0.5", "alpha=0.75"),
        PARENT.replace("SCALE = 2.0", "SCALE = 1.0").replace("alpha=0.5", "alpha=0.1"),
    ):
        result = _cls(PARENT, child)
        assert result.edit_class == HYPERPARAMETER_TWEAK, child
    kw_parent = "def f(x):\n    return round(x, ndigits=2)\n"
    assert _cls(kw_parent, kw_parent.replace("2", "3")).edit_class == HYPERPARAMETER_TWEAK


def test_mixed_setting_and_inline_literal_is_retuning():
    child = PARENT.replace("SCALE = 2.0", "SCALE = 2.5").replace("v * 3", "v * 5")
    result = _cls(PARENT, child)
    assert result.edit_class == CONSTANT_RETUNING
    assert result.features.constants_changed == 2


def test_dead_code_churn():
    unreachable = PARENT.replace(
        "    return total * alpha\n", "    return total * alpha\n    total = -1\n"
    )
    assert _cls(PARENT, unreachable).edit_class == DEAD_CODE_CHURN
    unused_helper = PARENT + "\n\ndef _unused(x):\n    return x ** 2\n"
    assert _cls(PARENT, unused_helper).edit_class == DEAD_CODE_CHURN
    if_false = PARENT.replace(
        "    total = 0\n", "    total = 0\n    if False:\n        total = 99\n"
    )
    assert _cls(PARENT, if_false).edit_class == DEAD_CODE_CHURN
    # Editing a private unused helper on both sides is still dead churn.
    a = PARENT + "\n\ndef _unused(x):\n    return x ** 2\n"
    b = PARENT + "\n\ndef _unused(x):\n    return x ** 3 + 1\n"
    assert _cls(a, b).edit_class == DEAD_CODE_CHURN


def test_dead_code_rule_yields_when_evaluator_saw_breakage():
    # Removing an unreferenced public function may remove the entry point.
    parent = PARENT + "\n\ndef run():\n    return solve([1, 2])\n"
    result = _cls(parent, PARENT, parent_valid=True, child_valid=False)
    assert result.edit_class != DEAD_CODE_CHURN
    assert _cls(parent, PARENT).edit_class == DEAD_CODE_CHURN


def test_reversion_to_grandparent():
    grandparent = PARENT
    parent = PARENT.replace("v * 3", "v * 3 + 1")
    child = PARENT.replace("# none", "")
    result = _cls(parent, child, ancestors=[grandparent])
    assert result.edit_class == REVERSION
    assert result.reverted_to_index == 0
    # Without ancestry the same edit is ordinary logic.
    assert _cls(parent, child).edit_class == ALGORITHMIC_REFINEMENT


def test_reversion_ignores_formatting_differences():
    grandparent = PARENT.replace("total = 0", "total   =   0  # start")
    parent = PARENT.replace("v * 3", "v * 3 + 1")
    assert _cls(parent, PARENT, ancestors=[grandparent]).edit_class == REVERSION


def test_bugfix_from_syntax_error_and_from_evaluator_verdict():
    broken = PARENT.replace("def solve(values, alpha=0.5):", "def solve(values, alpha=0.5)")
    result = _cls(broken, PARENT)
    assert result.edit_class == BUGFIX
    assert result.rule == "bugfix:parent_syntax_error"
    child = PARENT.replace("return total * alpha", "return float(total) * alpha")
    result = _cls(PARENT, child, parent_valid=False, child_valid=True)
    assert result.edit_class == BUGFIX
    assert result.rule == "bugfix:invalid_to_valid"


def test_refactor_rename_only():
    child = PARENT.replace("total", "acc").replace("helper", "scaled")
    assert _cls(PARENT, child).edit_class == REFACTOR


def test_renaming_a_builtin_call_is_not_a_refactor():
    parent = "def f(x):\n    return abs(x)\n"
    child = "def f(x):\n    return round(x)\n"
    assert _cls(parent, child).edit_class != REFACTOR


def test_cosmetic_comments_docstrings_and_formatting():
    child = PARENT.replace('"""Score a list."""', '"""Score a list of numbers."""')
    child = child.replace("total = 0", "total = 0  # running sum")
    child = child.replace("def helper(values):", "def helper( values ):")
    assert _cls(PARENT, child).edit_class == COSMETIC


# ------------------------------------------------------------ edge cases


def test_empty_diff_is_unclassifiable_no_change():
    result = _cls(PARENT, PARENT)
    assert result.edit_class == UNCLASSIFIABLE
    assert result.reason == NO_CHANGE
    assert not result.classified
    # Line endings alone are not a change.
    assert _cls(PARENT, PARENT.replace("\n", "\r\n")).reason == NO_CHANGE


def test_whitespace_only_change_is_cosmetic():
    child = PARENT.replace("\n\n\ndef solve", "\n\n\n\n\ndef solve") + "\n\n"
    result = _cls(PARENT, child)
    assert result.edit_class == COSMETIC
    assert result.features.lines_added >= 1


def test_syntax_errors_are_typed_unclassifiable():
    broken = PARENT.replace("return total * alpha", "return total *")
    assert _cls(PARENT, broken).reason == CHILD_SYNTAX_ERROR
    assert _cls(broken, broken + "x = (\n").reason == PARENT_AND_CHILD_SYNTAX_ERROR


def test_missing_source_and_non_python_change():
    assert _cls(None, PARENT).reason == MISSING_SOURCE
    parent = {"main.py": PARENT, "notes.txt": "a"}
    child = {"main.py": PARENT, "notes.txt": "b"}
    result = _cls(parent, child)
    assert result.reason == NON_PYTHON_CHANGE
    assert result.features.other_files_changed == 1


def test_large_rewrite_is_structural():
    child = "\n".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(40))
    result = _cls(PARENT, child)
    assert result.edit_class == STRUCTURAL_REWRITE
    assert result.features.defs_added >= 40


def test_multi_file_workspace_classifies_python_files():
    parent = {"main.py": PARENT, "util.py": "K = 1\n"}
    child = {"main.py": PARENT, "util.py": "K = 2\n"}
    assert _cls(parent, child).edit_class == HYPERPARAMETER_TWEAK


def test_classification_is_deterministic():
    child = PARENT.replace("v * 3", "v * 4")
    records = {json.dumps(_cls(PARENT, child).to_record(), sort_keys=True) for _ in range(5)}
    assert len(records) == 1


# ------------------------------------------------------------ analyzer on rows


def _row(pid, code, *, parent=None, generation=0, fitness=1.0, valid=True, **metadata):
    row = {
        "id": pid,
        "code": code,
        "fitness": fitness,
        "generation": generation,
        "parent_id": parent,
        "lineage": [],
        "metadata": metadata,
        "metrics": {},
        "evaluation": {"is_valid": valid},
    }
    return row


def _legacy_rows():
    # Old-style rows: no proposal_lineage, no llm_calls, no lineage list.
    v1 = PARENT.replace("v * 3", "v * 3 + 1")
    v2 = PARENT
    v3 = v2.replace("SCALE = 2.0", "SCALE = 3.0")
    rows = [
        _row("seed", PARENT, fitness=1.0, candidate_type="seed"),
        _row("a", v1, parent="seed", generation=1, fitness=2.0),
        _row("b", v2, parent="a", generation=2, fitness=1.0),
        _row("c", v3, parent="b", generation=3, fitness=1.0),
        _row("d", v3 + "x = (\n", parent="c", generation=4, fitness=0.0, valid=False),
    ]
    for row in rows:
        del row["lineage"]
    return rows


def test_analyzer_handles_runs_without_lineage_records():
    analysis = analyze_history_rows(_legacy_rows())
    report = analysis.report
    assert report["schema"] == EVOTRACE_REPORT_SCHEMA
    assert report["run"]["lineage_sources"] == {"recorded": 0, "derived": 5}
    classes = {e["program_id"]: e["edit_class"] for e in analysis.edges}
    assert classes == {
        "a": ALGORITHMIC_REFINEMENT,
        "b": REVERSION,
        "c": HYPERPARAMETER_TWEAK,
        "d": UNCLASSIFIABLE,
    }
    edges = {e["program_id"]: e for e in analysis.edges}
    assert edges["b"]["reverted_to"] == "seed"
    assert edges["a"]["outcome"] == "improved"
    assert edges["a"]["fitness_delta"] == "1.000000000"
    assert edges["b"]["outcome"] == "regressed"
    assert edges["c"]["outcome"] == "unchanged"
    assert edges["d"]["outcome"] == "regressed"
    assert edges["d"]["unclassifiable_reason"] == CHILD_SYNTAX_ERROR
    assert all(e["schema"] == EVOTRACE_EDGE_SCHEMA for e in analysis.edges)
    # b re-adds the line a deleted: a byte-level reintroduction.
    assert edges["b"]["cycling"]["reintroduced_lines"] == 1
    assert report["cycling"]["reintroduced_lines"] == 1
    assert report["cycling"]["reversion_edges"] == 1
    assert report["lineage_sequences"] == [
        {
            "leaf_id": "d",
            "depth": 4,
            "classes": [ALGORITHMIC_REFINEMENT, REVERSION, HYPERPARAMETER_TWEAK, UNCLASSIFIABLE],
        }
    ]
    assert report["class_counts_by_island"]["unassigned"][REVERSION] == 1
    assert report["class_counts_by_model"]["unknown"][HYPERPARAMETER_TWEAK] == 1


def test_oscillating_line_is_counted():
    base = "def f(x):\n    y = x\n    return y\n"
    without = "def f(x):\n    return x\n"
    rows = [
        _row("s", base),
        _row("a", without, parent="s", generation=1),
        _row("b", base, parent="a", generation=2),
        _row("c", without, parent="b", generation=3),
    ]
    report = analyze_history_rows(rows).report
    # b re-adds "y = x" and "return y" (deleted by a); c re-adds "return x"
    # (deleted by b) and re-deletes both lines b reintroduced.
    assert report["cycling"]["reintroduced_lines"] == 3
    assert report["cycling"]["oscillating_lines"] == 2


def test_reintroduction_is_scoped_to_one_lineage():
    base = "def f(x):\n    y = x\n    return y\n"
    without = "def f(x):\n    return x\n"
    rows = [
        _row("s", without),
        _row("a", base, parent="s", generation=1),
        _row("b", without, parent="s", generation=1),
        _row("c", without.replace("x\n", "x + 0\n"), parent="b", generation=2),
    ]
    # Sibling "a" never deleted a line, so "b"'s branch sees no reintroduction.
    report = analyze_history_rows(rows).report
    assert report["cycling"]["reintroduced_lines"] == 0


def test_missing_parent_and_bad_rows_are_reported_not_fatal():
    rows = [
        _row("s", PARENT),
        _row("orphan", PARENT, parent="gone", generation=3),
        {"code": "x = 1\n"},
    ]
    analysis = analyze_history_rows(rows)
    edges = {e["program_id"]: e for e in analysis.edges}
    assert edges["orphan"]["unclassifiable_reason"] == MISSING_PARENT
    codes = sorted(i["code"] for i in analysis.report["issues"])
    assert codes == ["missing_program_id", "unknown_parent"]


def test_lineage_cycle_is_reported_not_fatal():
    rows = [
        _row("s", PARENT),
        _row("x", PARENT + "a = 1\n", parent="y", generation=1),
        _row("y", PARENT + "a = 2\n", parent="x", generation=1),
    ]
    analysis = analyze_history_rows(rows)
    assert analysis.edges == ()
    assert sorted((i["program_id"], i["code"]) for i in analysis.report["issues"]) == [
        ("x", "cycle"),
        ("y", "cycle"),
    ]


def test_seed_only_run_has_no_edges(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "history.jsonl").write_text(json.dumps(_row("s", PARENT)) + "\n", encoding="utf-8")
    analysis = analyze_run(run)
    assert analysis.edges == ()
    assert analysis.report["run"]["edges"] == 0
    assert "Edges: 0" in analysis.markdown()


def test_analyze_run_requires_history(tmp_path):
    with pytest.raises(EvoTraceError):
        analyze_run(tmp_path)


def test_outputs_are_byte_identical_and_lf_only(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in _legacy_rows()), encoding="utf-8"
    )
    first = {p.name: p.read_bytes() for p in write_outputs(analyze_run(run), tmp_path / "o1")}
    second = {p.name: p.read_bytes() for p in write_outputs(analyze_run(run), tmp_path / "o2")}
    assert first == second
    assert set(first) == {
        "evotrace_report.json",
        "evotrace_edges.jsonl",
        "evotrace_summary.md",
        "evotrace_class_counts.csv",
    }
    for data in first.values():
        assert b"\r" not in data
    csv_lines = first["evotrace_class_counts.csv"].decode().splitlines()
    assert csv_lines[0].split(",")[1:] == [*EDIT_CLASSES, UNCLASSIFIABLE]
    assert len(csv_lines) == 1 + 4


# ------------------------------------------------------------ offline evolve run


@pytest.fixture(scope="module")
def evolved_run(tmp_path_factory) -> Path:
    import libreevolve.core.loop as loop_module
    from libreevolve.cli import _build_config
    from libreevolve.core.loop import evolve
    from libreevolve.problems.loader import load_problem
    from tests.core.test_loop_characterization import _FakeLLM

    examples = REPO / "libreevolve" / "problems" / "examples"
    diff = "<<<SEARCH\n    return x + 1\n===\n    return x * (x + 1)\n>>>REPLACE"
    tmp_path = tmp_path_factory.mktemp("evotrace_run")
    problem = load_problem(examples / "embedded_evaluate_math")
    generations = 4
    config = _build_config(
        problem,
        max_generations=generations,
        max_evaluations=generations + 1,
        max_llm_calls=generations,
        max_llm_provider_attempts=generations,
        seed=1234,
    )
    config.mutation_mode = "diff"
    config.log_dir = str(tmp_path / "runs")
    llm = _FakeLLM(responses=(diff,))
    with patch.object(loop_module, "build_llm", return_value=llm):
        evolve(problem, config)
    return tmp_path / "runs" / problem.name


def test_offline_evolve_run_end_to_end(evolved_run, tmp_path):
    history = [
        json.loads(line)
        for line in (evolved_run / "history.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    before = (evolved_run / "history.jsonl").read_bytes()
    analysis = analyze_run(evolved_run)
    report = analysis.report
    generated = [row for row in history if row["parent_id"] is not None]
    assert report["run"]["programs"] == len(history)
    assert report["run"]["edges"] == len(generated) > 0
    assert report["run"]["lineage_sources"]["recorded"] == len(history)
    assert report["issues"] == []
    assert sum(report["class_counts"].values()) == len(generated)
    for edge in analysis.edges:
        assert edge["edit_class"] in (*EDIT_CLASSES, UNCLASSIFIABLE)
        assert edge["role"] != ""
    # The first scripted diff changes the seed's logic.
    first = analysis.edges[0]
    assert first["edit_class"] in (ALGORITHMIC_REFINEMENT, STRUCTURAL_REWRITE)
    # Analysis never writes into the run directory.
    assert (evolved_run / "history.jsonl").read_bytes() == before
    assert not (evolved_run / "evotrace_report.json").exists()

    out = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, "-B", "-m", "libreevolve.tools.evotrace", str(evolved_run),
         "--out-dir", str(out)],
        cwd=REPO, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    saved = json.loads((out / "evotrace_report.json").read_text(encoding="utf-8"))
    assert saved == json.loads(analysis.report_json())


def test_module_entry_point_prints_summary(evolved_run, capsys):
    assert evotrace.main([str(evolved_run)]) == 0
    assert "# Edit-taxonomy summary" in capsys.readouterr().out
    assert evotrace.main([str(evolved_run), "--format", "csv"]) == 0
    assert capsys.readouterr().out.startswith("generation,")
    assert evotrace.main([str(evolved_run / "missing")]) == 2
