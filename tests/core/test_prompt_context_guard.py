"""Prompt context snapshots record every included program ID; held-out scores never render.

All data here is fictional and offline. No model is called.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    HeldOutIsolationError,
    discover_held_out_partition,
)
from libreevolve.core.prompt import DEFAULT_TEMPLATE, PromptSampler
from libreevolve.core.prompt_context_snapshot import (
    MAX_SNAPSHOT_PROGRAMS,
    PROMPT_CONTEXT_SNAPSHOT_SCHEMA,
    SnapshotProgram,
    build_prompt_context_snapshot,
    find_held_out_score_markers,
    is_held_out_score_label,
    text_held_out_score_labels,
)
from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

HELD_OUT_TEXT = '{"case": "fictional-hidden-case-19", "target": 83, "note": "synthetic"}\n'
ADMITTED = {"admitted": True, "reason": "new_cell"}


def _problem(tmp_path: Path, *, held_out: bool = False) -> Problem:
    problem_dir = tmp_path / "ctx_problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n    return {'score': 0.5, 'is_valid': True}\n",
        encoding="utf-8",
    )
    if held_out:
        cases = problem_dir / HELD_OUT_DIRNAME / "cases"
        cases.mkdir(parents=True, exist_ok=True)
        (cases / "case_19.json").write_bytes(HELD_OUT_TEXT.encode("utf-8"))
    return Problem(
        name="ctx_problem",
        task_description="Improve the fictional packing heuristic solve().",
        metrics=[
            {"name": "score", "primary": True, "bounds": [0.0, 1.0]},
            {"name": "speed", "bounds": [0.0, 1.0]},
        ],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x = 1\n"],
        problem_dir=problem_dir,
    )


def _guarded_sampler(tmp_path: Path, **kwargs) -> tuple[PromptSampler, Problem]:
    problem = _problem(tmp_path, held_out=True)
    partition = discover_held_out_partition(problem.problem_dir)
    assert partition is not None
    sampler = PromptSampler(
        holdout_guard=HoldoutLeakGuard.from_partition(partition), **kwargs
    )
    return sampler, problem


def _parent(**kwargs) -> Program:
    values = {
        "id": "parent-a1",
        "code": "def solve(items):\n    return sorted(items)\n",
        "fitness": 0.5,
        "metrics": {"score": 0.5, "speed": 0.25},
    }
    values.update(kwargs)
    return Program(**values)


def _inspiration(index: int, **kwargs) -> Program:
    values = {
        "id": f"insp-{index}",
        "code": f"def solve(items):\n    return list(items)  # variant {index}\n",
        "fitness": 0.4 + index / 100,
        "metrics": {"score": 0.4 + index / 100, "speed": 0.1 * index},
    }
    values.update(kwargs)
    return Program(**values)


# --- snapshot provenance -----------------------------------------------------


def test_snapshot_records_parent_and_every_rendered_inspiration_id(tmp_path):
    sampler = PromptSampler()
    inspirations = [_inspiration(1), _inspiration(2)]
    prompt = sampler.build(_parent(), inspirations, _problem(tmp_path), "")

    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["schema"] == PROMPT_CONTEXT_SNAPSHOT_SCHEMA
    assert snapshot["included_program_ids"] == ["parent-a1", "insp-1", "insp-2"]
    assert snapshot["omitted_program_ids"] == []
    roles = [(p["program_id"], p["role"], p["evidence"]) for p in snapshot["programs"]]
    assert roles == [
        ("parent-a1", "parent", "parent_code_section"),
        ("insp-1", "inspiration", "inspiration_header"),
        ("insp-2", "inspiration", "inspiration_header"),
    ]
    insp = snapshot["programs"][1]
    assert insp["fitness"] == pytest.approx(0.41)
    assert insp["metric_names"] == ["score", "speed"]
    # The channels the issue names all reach the default prompt.
    for channel in (
        "task",
        "parent_code",
        "parent_metrics",
        "inspirations",
        "mutation_instructions",
    ):
        assert snapshot["channels"][channel]["status"] == "rendered", channel
    assert "Improve the fictional packing heuristic" in prompt
    assert "variant 2" in prompt and "speed=" in prompt
    assert snapshot["holdout_guard"] == {
        "active": False,
        "score_scan_policy": "libreevolve.prompt_holdout_score_scan.v1",
        "score_scan": "not_run",
    }


def test_snapshot_is_deterministic_json_and_does_not_change_prompt_text(tmp_path):
    problem = _problem(tmp_path)
    first, second = PromptSampler(), PromptSampler()
    prompt_a = first.build(_parent(), [_inspiration(1)], problem, "")
    prompt_b = second.build(_parent(), [_inspiration(1)], problem, "")
    assert prompt_a == prompt_b
    snap_a = first.last_metadata["prompt_context_snapshot"]
    snap_b = second.last_metadata["prompt_context_snapshot"]
    assert snap_a == snap_b
    assert json.loads(json.dumps(snap_a)) == snap_a
    # Program IDs are recorded as metadata only: the default template text
    # does not gain them.
    assert "parent-a1" not in prompt_a and "insp-1" not in prompt_a
    assert first.last_metadata["prompt_sha256"] == second.last_metadata["prompt_sha256"]


def test_snapshot_marks_inspirations_beyond_the_policy_limit_as_omitted(tmp_path):
    sampler = PromptSampler()
    sampler.build(
        _parent(),
        [_inspiration(1), _inspiration(2), _inspiration(3)],
        _problem(tmp_path),
        "",
        context_policy={"inspiration_limit": 1},
    )
    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["included_program_ids"] == ["parent-a1", "insp-1"]
    assert snapshot["omitted_program_ids"] == ["insp-2", "insp-3"]
    evidence = {p["program_id"]: p["evidence"] for p in snapshot["programs"]}
    assert evidence["insp-2"] == "dropped_by_inspiration_limit"


def test_snapshot_fails_closed_for_formatted_parent(tmp_path):
    sampler = PromptSampler()
    sampler.build(_parent(), [_inspiration(1)], _problem(tmp_path), "",
                  template=DEFAULT_TEMPLATE.replace("{parent_code}", "{parent_code:.0s}"))
    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["programs"][0]["included"] is None
    assert snapshot["programs"][0]["evidence"] == "unknown_after_template_formatting"
    assert snapshot["channel_evidence_scope"] == "before_template_formatting"
    assert "insp-1" in snapshot["included_program_ids"]


def test_snapshot_marks_disabled_inspiration_channel(tmp_path):
    sampler = PromptSampler()
    sampler.build(
        _parent(),
        [_inspiration(1)],
        _problem(tmp_path),
        "",
        context_policy={"disabled_sections": ["inspirations"]},
    )
    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["channels"]["inspirations"]["status"] == "disabled_by_policy"
    assert snapshot["included_program_ids"] == ["parent-a1"]
    assert snapshot["programs"][1]["evidence"] == "inspirations_disabled_by_policy"


def test_snapshot_marks_inspirations_dropped_by_the_section_packer(tmp_path):
    problem = _problem(tmp_path)
    inspirations = [
        _inspiration(index, code="x = 0\n" + "# padding line\n" * 400)
        for index in (1, 2)
    ]
    unbounded = PromptSampler()
    unbounded.build(_parent(), inspirations, problem, "")
    budget = len(DEFAULT_TEMPLATE) + 2500
    sampler = PromptSampler(max_prompt_chars=budget)
    prompt = sampler.build(_parent(), inspirations, problem, "")
    assert len(prompt) <= budget
    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["channels"]["inspirations"]["status"] == "omitted_by_packer"
    assert snapshot["included_program_ids"] == ["parent-a1"]
    assert snapshot["omitted_program_ids"] == ["insp-1", "insp-2"]


def test_snapshot_records_semantic_delta_children_by_id(tmp_path):
    sampler = PromptSampler(context_mode="semantic_delta")
    base = Program(
        id="delta-parent",
        files={"main.py": "def solve(items):\n    return items\n"},
        fitness=0.3,
        metrics={"score": 0.3},
        evaluation={"is_valid": True},
    )
    child = Program(
        id="delta-child",
        files={"main.py": "def solve(items):\n    return sorted(items)\n"},
        fitness=0.6,
        generation=1,
        parent_id="delta-parent",
        metrics={"score": 0.6},
        evaluation={"is_valid": True},
    )
    assert sampler.observe_child(base, child, ADMITTED) is not None
    sampler.build(_parent(), [_inspiration(1)], _problem(tmp_path), "")
    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["included_program_ids"] == ["parent-a1", "insp-1", "delta-child"]
    entry = snapshot["programs"][-1]
    assert entry["role"] == "semantic_delta_child"
    assert entry["evidence"] == "program_id_listed"


def test_snapshot_bounds_program_entries():
    candidates = [
        SnapshotProgram(program_id=f"p{index}", role="inspiration", visible_index=index)
        for index in range(MAX_SNAPSHOT_PROGRAMS + 5)
    ]
    snapshot = build_prompt_context_snapshot(
        template_fields={"inspirations"},
        channel_names={"inspirations"},
        render_values={"inspirations": "--- Inspiration 1 (fitness 0.1)"},
        candidates=candidates,
        visible_inspiration_count=1,
        holdout_guard_active=False,
        score_scan_ran=False,
    )
    assert len(snapshot["programs"]) == MAX_SNAPSHOT_PROGRAMS
    assert snapshot["programs_truncated"] == 5
    assert snapshot["included_program_ids"] == ["p0"]


# --- held-out guard regressions ------------------------------------------------


def _assert_blocked(sampler: PromptSampler, exc: PromptLeakError, location: str) -> None:
    assert isinstance(exc, HeldOutIsolationError)
    assert sampler.last_metadata == {}
    assert sampler.last_context_text == ""
    record = exc.to_record()
    assert record["action"] == "blocked"
    assert any(location in finding.get("location", "") for finding in record["findings"])
    text = json.dumps(record) + str(exc)
    for secret in ("held_out_accuracy", "holdout_rmse", "0.93", "0.88", "0.77"):
        assert secret not in text


def test_held_out_score_in_parent_evaluation_never_reaches_prompt(tmp_path):
    sampler, problem = _guarded_sampler(tmp_path)
    parent = _parent(
        evaluation={
            "is_valid": True,
            "metadata": {"validator_metadata": {"held_out_accuracy": 0.93}},
        }
    )
    with pytest.raises(PromptLeakError) as caught:
        sampler.build(parent, [], problem, "")
    _assert_blocked(sampler, caught.value, "score_marker:parent.evaluation")


def test_held_out_score_in_inspiration_output_stream_never_reaches_prompt(tmp_path):
    sampler, problem = _guarded_sampler(tmp_path)
    inspiration = _inspiration(
        1, evaluation={"is_valid": True, "stdout": "public=0.4 holdout_rmse=0.88\n"}
    )
    with pytest.raises(PromptLeakError) as caught:
        sampler.build(_parent(), [inspiration], problem, "")
    _assert_blocked(sampler, caught.value, "score_marker:inspiration[1].evaluation")


def test_held_out_score_in_recent_failure_section_never_reaches_prompt(tmp_path):
    sampler, problem = _guarded_sampler(tmp_path)
    failures = [
        {
            "program_id": "child-9",
            "error": "validator_failed: held out accuracy = 0.77",
            "score": -1.0,
        }
    ]
    with pytest.raises(PromptLeakError) as caught:
        sampler.build(_parent(), [], problem, "", recent_failures=failures)
    _assert_blocked(sampler, caught.value, "score_marker:section:recent_failures")


def test_held_out_case_text_in_inspiration_code_never_reaches_prompt(tmp_path):
    sampler, problem = _guarded_sampler(tmp_path)
    leaking = _inspiration(1, code=f"CASES = {HELD_OUT_TEXT.strip()!r}\n")
    with pytest.raises(PromptLeakError):
        sampler.build(_parent(), [leaking], problem, "")
    assert sampler.last_metadata == {}


def test_held_out_metric_on_inspiration_never_reaches_prompt(tmp_path):
    sampler, problem = _guarded_sampler(tmp_path)
    leaking = _inspiration(1, metrics={"score": 0.4, "held_out_score": 0.9})
    with pytest.raises(PromptLeakError):
        sampler.build(_parent(), [leaking], problem, "")
    assert sampler.last_metadata == {}


def test_isolation_diagnostics_and_holdout_named_code_are_allowed(tmp_path):
    sampler, problem = _guarded_sampler(tmp_path)
    parent = _parent(
        code="def solve(items):\n    holdout = 0.2\n    return sorted(items)\n",
        evaluation={
            "is_valid": False,
            "error": "held_out_isolation_violation",
            "metadata": {
                "held_out_isolation": {
                    "reason": "held_out_metric_leak",
                    "message": "stage 'main' reported 1 held-out-labeled metric(s)",
                },
                "held_out_guard_dropped_chunk_count": 0,
            },
        },
    )
    failures = [
        {"program_id": "child-3", "error": "held_out_isolation_violation", "score": -0.2}
    ]
    prompt = sampler.build(parent, [_inspiration(1)], problem, "", recent_failures=failures)
    assert "holdout = 0.2" in prompt
    snapshot = sampler.last_metadata["prompt_context_snapshot"]
    assert snapshot["holdout_guard"]["active"] is True
    assert snapshot["holdout_guard"]["score_scan"] == "clean"
    assert snapshot["included_program_ids"] == ["parent-a1", "insp-1"]
    assert sampler.last_metadata["prompt_guard"]["action"] == "allowed"


def test_problems_without_held_out_guard_render_as_before(tmp_path):
    """No partition: no score scan, so existing prompts stay byte-identical."""
    parent = _parent(evaluation={"is_valid": True, "stdout": "holdout_rmse=0.88\n"})
    sampler = PromptSampler()
    sampler.build(parent, [], _problem(tmp_path), "")
    assert sampler.last_metadata["prompt_context_snapshot"]["holdout_guard"][
        "score_scan"
    ] == "not_run"


# --- scanner units ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("held_out_accuracy", True),
        ("HoldOutScore", True),
        ("test.heldout", True),
        ("held out accuracy", True),
        ("held_out_isolation_violation", False),
        ("held_out_guard_dropped_chunk_count", False),
        ("holdout_guard_active", False),
        ("threshold_out", False),
        ("household", False),
        ("score", False),
        (7, False),
    ],
)
def test_is_held_out_score_label(label, expected):
    assert is_held_out_score_label(label) is expected


def test_text_score_markers_need_a_value():
    assert text_held_out_score_labels("held_out_acc=0.91") == ("held_out_acc",)
    assert text_held_out_score_labels('{"holdout_rmse": 1.5}') == ("holdout_rmse",)
    assert text_held_out_score_labels("heldout_pass: true") == ("heldout_pass",)
    assert text_held_out_score_labels("the held out accuracy = .5") != ()
    assert text_held_out_score_labels("error=held_out_isolation_violation") == ()
    assert text_held_out_score_labels("held-out cases are never shown") == ()
    assert text_held_out_score_labels("Note: holdout data stays private") == ()
    assert text_held_out_score_labels(None) == ()


def test_structural_scan_reports_scan_limit_for_overdeep_payload():
    deep: dict = {}
    cursor = deep
    for _ in range(64):
        cursor["next"] = {}
        cursor = cursor["next"]
    parent = Program(id="deep-1", code="x = 1\n", fitness=0.1)
    object.__setattr__(parent, "evaluation", deep)
    findings = find_held_out_score_markers([("parent", parent)])
    assert [finding.reason.value for finding in findings] == ["scan_limit_exceeded"]


def test_proposal_metadata_is_scanned_but_other_metadata_is_not():
    parent = Program(
        id="meta-1",
        code="x = 1\n",
        fitness=0.1,
        metadata={
            "proposal": {"hypothesis": "raise heldout_score: 0.9 by sorting"},
            "prompt_diagnostics": {"holdout_guard_active": True, "held_out_split": 3},
        },
    )
    findings = find_held_out_score_markers([("parent", parent)])
    assert [finding.location for finding in findings] == [
        "score_marker:parent.metadata.proposal"
    ]


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_holdout_guard_catches_json_escaped_case_text(tmp_path, ensure_ascii):
    problem_dir = tmp_path / "escaped"
    cases = problem_dir / HELD_OUT_DIRNAME
    cases.mkdir(parents=True)
    case = 'line one "quoted" café\nline two \\ backslash target=83\n'
    (cases / "case.txt").write_bytes(case.encode("utf-8"))
    guard = HoldoutLeakGuard.from_partition(discover_held_out_partition(problem_dir))
    escaped = json.dumps(case.strip(), ensure_ascii=ensure_ascii)
    findings = guard.scan(f"Content-JSON:\n{escaped}\n")
    assert [finding.reason.value for finding in findings] == ["holdout_text_leak"]
    assert guard.report()["text_fragment_count"] == 1
