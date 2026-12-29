import json
import shutil
from pathlib import Path

import pytest

from libreevolve.tools.intent_formulation import audit_problem_intent


EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples"


@pytest.fixture
def problem(tmp_path):
    target = tmp_path / "problem"
    shutil.copytree(EXAMPLES / "sorting", target)
    return target


def task(problem, text):
    (problem / "task_description.txt").write_text(text, encoding="utf-8")


def codes(report):
    return {item["code"] for item in report["findings"]}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Maximize accuracy.", "direction_consistent"),
        ("Minimize accuracy.", "direction_conflict"),
        ("Maximize accuracy. Minimize accuracy.", "direction_conflict"),
        ("Compute accuracy for each case.", "direction_unspecified"),
        ("Minimize runtime. Accuracy is reported.", "direction_unspecified"),
        ("Accuracy: higher is better.", "direction_consistent"),
        ("Accuracy: lower is better.", "direction_conflict"),
    ],
)
def test_directions(problem, text, expected):
    task(problem, text)
    report = audit_problem_intent(problem)
    assert report["checks"]["direction"] == expected
    assert report["schema"] == "problem_intent_audit.v1"
    assert report["checks"]["seed_metrics"] == "not_run"
    assert report["checks"]["negative_control"] == "not_run"
    assert json.loads(json.dumps(report)) == report


def test_secondary_direction_does_not_imply_primary_direction(tmp_path):
    target = EXAMPLES / "bin_packing"
    report = audit_problem_intent(target)
    assert report["checks"]["direction"] == "direction_unspecified"
    assert "direction_conflict" not in codes(report)


@pytest.mark.parametrize("name", ["bin_packing", "scheduling_vector_bp", "sorting"])
def test_bundled_examples(name):
    report = audit_problem_intent(EXAMPLES / name)
    assert report["checks"]["direction"] == "direction_unspecified"
    assert not any(f["severity"] == "error" for f in report["findings"])


def test_labels_in_task_and_prompt_context_are_not_echoed(problem):
    task(problem, "Maximize accuracy. held_out_accuracy=0.123")
    context = problem / "context"
    context.mkdir(exist_ok=True)
    (context / "protected-name.txt").write_text("HoldoutScore=0.987", encoding="utf-8")
    report = audit_problem_intent(problem)
    assert [f["location"] for f in report["findings"] if f["code"] == "held_out_label"] == [
        "task_description.txt", "context"
    ]
    output = json.dumps(report)
    assert "0.123" not in output and "0.987" not in output
    assert "protected-name" not in output


def test_existing_loader_rejects_reference_without_echo(problem):
    task(problem, "Maximize accuracy. Read held_out/private-name.txt")
    report = audit_problem_intent(problem)
    assert "held_out_reference" in codes(report)
    assert report["checks"]["direction"] == "not_run"
    assert "private-name" not in json.dumps(report)


def test_held_out_fragment_is_not_echoed(problem):
    held = problem / "held_out"
    held.mkdir()
    (held / "private.txt").write_text("unusual protected fragment content", encoding="utf-8")
    task(problem, "Maximize accuracy. unusual protected fragment content")
    report = audit_problem_intent(problem)
    assert "held_out_isolation" in codes(report)
    assert "unusual protected fragment content" not in json.dumps(report)


def test_does_not_execute_validator(problem):
    (problem / "validate.py").write_text("raise RuntimeError('executed')", encoding="utf-8")
    assert audit_problem_intent(problem)["checks"]["seed_metrics"] == "not_run"


def test_minimizing_primary_and_negation(problem):
    metrics = problem / "metrics.yaml"
    metrics.write_text(metrics.read_text(encoding="utf-8").replace("maximize", "minimize"), encoding="utf-8")
    task(problem, "Minimize accuracy.")
    assert audit_problem_intent(problem)["checks"]["direction"] == "direction_consistent"
    task(problem, "Do not maximize accuracy.")
    assert audit_problem_intent(problem)["checks"]["direction"] == "direction_unspecified"


def test_context_selection_and_loader_copy_guard(problem):
    context = problem / "context"
    context.mkdir(exist_ok=True)
    (context / "context.yaml").write_text('exclude: ["excluded.txt"]\n', encoding="utf-8")
    (context / "excluded.txt").write_text("held_out_score=123", encoding="utf-8")
    assert "held_out_label" not in codes(audit_problem_intent(problem))
    held = problem / "held_out"
    held.mkdir()
    fragment = "unique protected evidence content"
    (held / "evidence.txt").write_text(fragment, encoding="utf-8")
    (context / "copy.txt").write_text(fragment, encoding="utf-8")
    report = audit_problem_intent(problem)
    assert "held_out_isolation" in codes(report)
    assert fragment not in json.dumps(report)


def test_malformed_problem_yields_safe_load_failure(problem):
    (problem / "metrics.yaml").write_text("bad: private-marker", encoding="utf-8")
    report = audit_problem_intent(problem)
    assert "load_failed" in codes(report)
    assert "private-marker" not in json.dumps(report)
    assert report["checks"]["held_out_markers"] == "not_run"
