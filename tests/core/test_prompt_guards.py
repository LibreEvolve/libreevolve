"""Offline tests for prompt example-copy detection and held-out leak preflight.

Every fixture is synthetic. No model requests are made: the end-to-end runs
use an in-process fake LLM.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
import libreevolve.core.prompt_guards as guards
from libreevolve.core.config import Config
from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    HeldOutIsolationError,
    discover_held_out_partition,
)
from libreevolve.core.loop import evolve
from libreevolve.core.prompt import PromptSampler, _render_mutation_instructions
from libreevolve.core.prompt_guards import (
    ILLUSTRATIVE_MUTATION_EXAMPLE,
    PROMPT_GUARD_POLICY,
    ExampleCopyGuard,
    HoldoutLeakGuard,
    PromptExample,
    PromptGuardReason,
    PromptLeakError,
    default_prompt_examples,
    detect_example_copies,
    guard_record_copy,
    validate_prompt_example_guard_mode,
    validate_prompt_guard_examples,
    validate_prompt_holdout_labels,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

HELD_OUT_TEXT = '{"case": "synthetic-held-out-7", "target": 41, "note": "fictional"}\n'
HOLDOUT_LABEL = "synthetic-holdout-case-7"


def _reasons(findings) -> list[str]:
    return [finding.reason.value for finding in findings]


# --- example-copy detection -------------------------------------------------


def test_reformatted_verbatim_copy_of_format_example_is_detected():
    child = {"main.py": "x = 1\n\ndef   foo( ) :\n\n        return  2\n"}
    findings = detect_example_copies(child, default_prompt_examples(), {"main.py": "x = 1\n"})
    assert _reasons(findings) == ["example_copy_verbatim"]
    assert findings[0].ref == "mutation_format_replace"
    assert findings[0].location == "main.py"


def test_longer_literal_is_not_a_token_copy():
    child = {"main.py": "def foo():\n    return 20\n"}
    assert detect_example_copies(child, default_prompt_examples(), {}) == ()


def test_renamed_copy_of_format_example_is_detected():
    child = {"main.py": "x = 1\ndef compute_answer():\n    return 2\n"}
    findings = detect_example_copies(child, default_prompt_examples(), {"main.py": "x = 1\n"})
    assert _reasons(findings) == ["example_copy_renamed"]
    assert findings[0].ref == "mutation_format_replace"


def test_renamed_copy_nested_inside_class_and_if_body_is_detected():
    child = {
        "pkg/mod.py": (
            "class Solver:\n"
            "    '''A docstring.'''\n"
            "    if True:\n"
            "        def renamed(self_less):\n"
            "            pass\n"
            "        def other():\n"
            "            return 1\n"
        )
    }
    findings = detect_example_copies(child, default_prompt_examples(), {})
    assert _reasons(findings) == ["example_copy_renamed"]
    assert findings[0].ref == "mutation_format_search"


CONFIGURED_EXAMPLE = (
    "def pack(items, capacity):\n"
    "    '''Illustrative greedy packer.'''\n"
    "    total = 0\n"
    "    for item in items:\n"
    "        if total + item <= capacity:\n"
    "            total += item\n"
    "    return total\n"
)


def test_configured_multi_statement_example_renamed_with_comments_is_detected():
    guard = ExampleCopyGuard.from_config("reject", [CONFIGURED_EXAMPLE])
    child = {
        "main.py": (
            "import math\n"
            "def greedy(xs, cap):  # adversarial rename + comments\n"
            "    acc = 0\n"
            "    for x in xs:\n"
            "        # keep within capacity\n"
            "        if acc + x <= cap:\n"
            "            acc += x\n"
            "    return acc\n"
        )
    }
    record = guard.check({"main.py": "import math\n"}, child)
    assert record is not None
    assert record["policy"] == PROMPT_GUARD_POLICY
    assert record["action"] == "rejected"
    assert record["reasons"] == ["example_copy_renamed"]
    assert record["findings"] == [
        {"reason": "example_copy_renamed", "ref": "configured_0", "location": "main.py"}
    ]


def test_structural_change_is_not_a_renamed_copy():
    guard = ExampleCopyGuard.from_config("reject", [CONFIGURED_EXAMPLE])
    child = {
        "main.py": (
            "def greedy(xs, cap):\n"
            "    acc = 0\n"
            "    for x in sorted(xs, reverse=True):\n"
            "        if acc + x <= cap:\n"
            "            acc += x\n"
            "    return acc\n"
        )
    }
    assert guard.check({}, child) is None


def test_copy_already_in_parent_file_is_not_reported_but_new_file_copy_is():
    parent = {"main.py": "def foo():\n    return 2\n"}
    child = {
        "main.py": "def foo():\n    return 2\n\nVALUE = 3\n",
        "extra.py": "def bar():\n    return 2\n",
    }
    findings = detect_example_copies(child, default_prompt_examples(), parent)
    assert [(f.reason.value, f.location) for f in findings] == [
        ("example_copy_renamed", "extra.py")
    ]


def test_renaming_the_parent_copy_is_not_a_new_copy():
    parent = {"main.py": "def foo():\n    return 2\n"}
    child = {"main.py": "def renamed():\n    return 2\n"}
    assert detect_example_copies(child, default_prompt_examples(), parent) == ()


def test_non_python_and_unparseable_files_use_token_matching_only():
    child = {
        "notes.txt": "def baz():\n  return 2\n",
        "broken.py": "def foo():\n    return 2\n)))(\n",
        "data.txt": "def foo ( ) : return 2",
    }
    findings = detect_example_copies(child, default_prompt_examples(), {})
    assert [(f.reason.value, f.location) for f in findings] == [
        ("example_copy_verbatim", "broken.py"),
        ("example_copy_verbatim", "data.txt"),
    ]


def test_zero_width_characters_do_not_hide_a_verbatim_copy():
    child = {"main.txt": "def fo​o():\n    re⁠turn 2\n"}
    findings = detect_example_copies(child, default_prompt_examples(), {})
    assert _reasons(findings) == ["example_copy_verbatim"]


def test_oversized_file_is_reported_as_scan_limit(monkeypatch):
    monkeypatch.setattr(guards, "MAX_CANDIDATE_SCAN_CHARS", 32)
    findings = detect_example_copies({"big.py": "x = 1\n" * 20}, default_prompt_examples(), {})
    assert _reasons(findings) == ["scan_limit_exceeded"]
    assert findings[0].location == "big.py"


def test_comparison_budget_exhaustion_is_reported_not_passed(monkeypatch):
    monkeypatch.setattr(guards, "MAX_WINDOW_COMPARISONS", 3)
    code = "".join(f"def f{i}(a):\n    return a\n" for i in range(10))
    findings = detect_example_copies({"main.py": code}, default_prompt_examples(), {})
    assert "scan_limit_exceeded" in _reasons(findings)


def test_findings_are_deterministic_and_bounded():
    child = {f"m{i:02d}.py": f"def f{i}():\n    return 2\n" for i in range(50)}
    first = detect_example_copies(child, default_prompt_examples(), {})
    second = detect_example_copies(dict(reversed(list(child.items()))), default_prompt_examples(), {})
    assert first == second
    assert len(first) == guards.MAX_FINDINGS
    assert [f.location for f in first] == sorted(f.location for f in first)


@pytest.mark.parametrize(
    ("mode", "action"), [("warn", "warned"), ("reject", "rejected")]
)
def test_guard_modes_set_action(mode, action):
    record = ExampleCopyGuard.from_config(mode).check({}, {"a.py": "def q():\n    return 2\n"})
    assert record["mode"] == mode
    assert record["action"] == action


def test_off_mode_never_reports():
    guard = ExampleCopyGuard.from_config("off")
    assert guard.check({}, {"a.py": "def foo():\n    return 2\n"}) is None


def test_rendered_format_example_is_the_guarded_example():
    rendered = _render_mutation_instructions("diff")
    assert rendered.endswith(ILLUSTRATIVE_MUTATION_EXAMPLE)
    assert "def foo():\n    return 1\n===\ndef foo():\n    return 2\n>>>REPLACE" in rendered
    for example in default_prompt_examples():
        assert example.statements is not None


# --- validation -----------------------------------------------------------


@pytest.mark.parametrize("value", ["block", "", None, 1, "WARN"])
def test_invalid_guard_mode_is_rejected(value):
    with pytest.raises(ValueError, match="prompt_example_guard_mode"):
        validate_prompt_example_guard_mode(value)


@pytest.mark.parametrize(
    "value",
    ["def f(): pass", [""], ["   "], [1], ["?" * (guards.MAX_EXAMPLE_CHARS + 1)],
     ["x"] * (guards.MAX_EXAMPLES + 1)],
)
def test_invalid_guard_examples_are_rejected(value):
    with pytest.raises(ValueError, match="prompt_guard_examples"):
        validate_prompt_guard_examples(value)


@pytest.mark.parametrize("value", ["label", ["ab"], [" ​ a "], [3], ["x" * 1001]])
def test_invalid_holdout_labels_are_rejected(value):
    with pytest.raises(ValueError, match="prompt_holdout_labels"):
        validate_prompt_holdout_labels(value)


def test_config_validates_guard_fields(tmp_path):
    base = {"log_dir": str(tmp_path / "runs"), "problem_name": "guard_cfg"}
    config = Config(**base)
    assert config.prompt_example_guard_mode == "warn"
    assert config.prompt_guard_examples == []
    assert config.prompt_holdout_labels == []
    with pytest.raises(ValueError, match="prompt_example_guard_mode"):
        Config(**base, prompt_example_guard_mode="silent")
    with pytest.raises(ValueError, match="prompt_holdout_labels"):
        Config(**base, prompt_holdout_labels=["x"])


def test_prompt_example_requires_tokens():
    with pytest.raises(ValueError):
        PromptExample.from_text("empty", "   \n")


# --- held-out leak preflight ------------------------------------------------


def _held_out_partition(tmp_path: Path):
    problem_dir = tmp_path / "problem"
    held = problem_dir / HELD_OUT_DIRNAME / "cases"
    held.mkdir(parents=True)
    (held / "case_07.json").write_bytes(HELD_OUT_TEXT.encode("utf-8"))
    (problem_dir / HELD_OUT_DIRNAME / "tiny.txt").write_text("ok\n", encoding="utf-8")
    return problem_dir, discover_held_out_partition(problem_dir)


def _assert_no_holdout_text(text: str, partition) -> None:
    assert "synthetic-held-out-7" not in text
    assert "case_07" not in text
    assert HOLDOUT_LABEL not in text
    assert str(partition.root) not in text


def test_clean_prompt_passes_with_report(tmp_path):
    _, partition = _held_out_partition(tmp_path)
    guard = HoldoutLeakGuard.from_partition(partition, [HOLDOUT_LABEL])
    report = guard.require_clean("Improve the public solver. ok\n")
    assert report["action"] == "allowed"
    assert report["text_fragment_count"] == 1
    assert report["label_count"] == 1


@pytest.mark.parametrize(
    "prompt",
    [
        f"Context:\n{HELD_OUT_TEXT}",
        # Reflowed whitespace and indentation.
        '  {"case":   "synthetic-held-out-7",\n\t"target": 41, "note": "fictional"}',
        # Zero-width characters spliced into the held-out text.
        '{"case": "synthetic-​held-out-7", "target": 41, "note": "fic⁠tional"}',
        # CRLF line endings.
        HELD_OUT_TEXT.replace("\n", "\r\n"),
    ],
)
def test_held_out_text_in_prompt_fails_closed(tmp_path, prompt):
    _, partition = _held_out_partition(tmp_path)
    guard = HoldoutLeakGuard.from_partition(partition)
    with pytest.raises(PromptLeakError) as caught:
        guard.require_clean(prompt)
    error = caught.value
    assert isinstance(error, HeldOutIsolationError)
    assert error.reason == "holdout_text_leak"
    record = error.to_record()
    assert record["action"] == "blocked"
    assert record["reasons"] == ["holdout_text_leak"]
    serialized = json.dumps(record) + str(error)
    _assert_no_holdout_text(serialized, partition)
    assert record["findings"][0]["ref"].startswith("sha256:")


@pytest.mark.parametrize(
    "mention",
    [
        "see held_out/cases/case_07.json for answers",
        "see HELD_OUT\\cases\\Case_07.JSON for answers",
        "read ./held_out/cases/case_07.json",
    ],
)
def test_held_out_path_in_prompt_fails_closed(tmp_path, mention):
    _, partition = _held_out_partition(tmp_path)
    guard = HoldoutLeakGuard.from_partition(partition)
    findings = guard.scan(mention)
    assert _reasons(findings) == ["holdout_path_leak"]
    _assert_no_holdout_text(json.dumps([f.to_record() for f in findings]), partition)


def test_absolute_held_out_root_in_prompt_fails_closed(tmp_path):
    _, partition = _held_out_partition(tmp_path)
    guard = HoldoutLeakGuard.from_partition(partition)
    findings = guard.scan(f"data lives in {partition.root}")
    assert _reasons(findings) == ["holdout_path_leak"]
    windows_style = str(partition.root).replace("/", "\\").upper()
    assert _reasons(guard.scan(windows_style)) == ["holdout_path_leak"]


def test_configured_holdout_label_fails_closed_even_without_partition():
    guard = HoldoutLeakGuard.from_partition(None, [HOLDOUT_LABEL])
    assert guard.active
    with pytest.raises(PromptLeakError) as caught:
        guard.require_clean(f"previous failure on {HOLDOUT_LABEL}")
    assert caught.value.reason == "holdout_label_leak"
    assert HOLDOUT_LABEL not in json.dumps(caught.value.to_record())


def test_short_generic_held_out_text_is_not_a_leak(tmp_path):
    _, partition = _held_out_partition(tmp_path)
    guard = HoldoutLeakGuard.from_partition(partition)
    assert guard.scan("the answer is ok\n") == ()


def test_oversized_prompt_fails_closed(monkeypatch, tmp_path):
    _, partition = _held_out_partition(tmp_path)
    monkeypatch.setattr(guards, "MAX_PROMPT_SCAN_CHARS", 10)
    with pytest.raises(PromptLeakError) as caught:
        HoldoutLeakGuard.from_partition(partition).require_clean("x" * 11)
    assert caught.value.reason == "scan_limit_exceeded"


def test_guard_without_partition_or_labels_is_inactive():
    guard = HoldoutLeakGuard.from_partition(None)
    assert not guard.active
    assert guard.scan(HELD_OUT_TEXT) == ()


def test_guard_record_copy_keeps_only_bounded_known_fields():
    record = {
        "policy": PROMPT_GUARD_POLICY,
        "guard": "example_copy",
        "action": "warned",
        "reasons": ["example_copy_verbatim"],
        "findings": [{"reason": "example_copy_verbatim", "ref": "r", "extra": "drop"}] * 100,
        "unexpected": "drop",
    }
    copied = guard_record_copy(record)
    assert "unexpected" not in copied
    assert len(copied["findings"]) == guards.MAX_FINDINGS
    assert copied["findings"][0] == {"reason": "example_copy_verbatim", "ref": "r"}
    assert guard_record_copy({"policy": "other"}) is None


# --- PromptSampler integration ---------------------------------------------


def _sampler_problem(tmp_path: Path, *, task: str = "Improve x.") -> Problem:
    problem_dir = tmp_path / "sampler_problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n    return {'score': 0.5, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return Problem(
        name="guard_sampler",
        task_description=task,
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x=1\n"],
        problem_dir=problem_dir,
    )


def test_sampler_blocks_held_out_text_echoed_through_recent_failures(tmp_path):
    _, partition = _held_out_partition(tmp_path)
    sampler = PromptSampler(holdout_guard=HoldoutLeakGuard.from_partition(partition))
    parent = Program(code="x=1\n", fitness=0.5, id="parent-1")
    failures = [
        {
            "program_id": "child-1",
            "error": "validator_failed",
            "score": -1.0,
            "evaluation": {"stderr": f"expected {HELD_OUT_TEXT}"},
            "mutation_text": "x=2",
        }
    ]
    with pytest.raises(PromptLeakError):
        sampler.build(
            parent, [], _sampler_problem(tmp_path), "", recent_failures=failures
        )
    assert sampler.last_metadata == {}
    assert sampler.last_context_text == ""


def test_sampler_blocks_held_out_label_in_extra_context(tmp_path):
    sampler = PromptSampler(
        holdout_guard=HoldoutLeakGuard.from_partition(None, [HOLDOUT_LABEL])
    )
    parent = Program(code="x=1\n", fitness=0.5, id="parent-1")
    with pytest.raises(PromptLeakError):
        sampler.build(parent, [], _sampler_problem(tmp_path), f"hint: {HOLDOUT_LABEL}")


def test_sampler_records_allowed_guard_report_on_clean_prompt(tmp_path):
    _, partition = _held_out_partition(tmp_path)
    sampler = PromptSampler(holdout_guard=HoldoutLeakGuard.from_partition(partition))
    parent = Program(code="x=1\n", fitness=0.5, id="parent-1")
    prompt = sampler.build(parent, [], _sampler_problem(tmp_path), "")
    assert sampler.last_metadata["prompt_guard"]["action"] == "allowed"
    assert ILLUSTRATIVE_MUTATION_EXAMPLE in prompt


def test_sampler_rejects_non_guard_object():
    with pytest.raises(ValueError, match="holdout_guard"):
        PromptSampler(holdout_guard=object())


# --- evolve loop integration (offline fake LLM) ----------------------------


class _FakeLLM:
    def __init__(self, response: str):
        self.response = response
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self._lock = threading.Lock()
        self.namespace = "fake"
        self.prompts: list[str] = []

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        self.prompts.append(prompt)
        with self._lock:
            sequence = len(self.call_history) + 1
            call = {
                "id": f"{self.namespace}:call:{sequence}",
                "sequence_id": sequence,
                "role": role,
                "backend_idx": 0,
                "status": "ok",
                "prompt_chars": len(prompt),
                "output_chars": len(self.response),
            }
            self.call_history.append(call)
            self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return self.response, 0

    def record_reward(self, idx, reward, call_id=None):
        return {
            "record_type": "reward",
            "call_id": call_id,
            "backend_idx": idx,
            "reward": reward,
            "reward_raw": reward,
            "rewarded": True,
        }


def _loop_problem(tmp_path: Path, *, task: str = "Improve x.") -> Problem:
    problem = _sampler_problem(tmp_path, task=task)
    (problem.problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    return {'score': 1.0 if 'x=2' in code else 0.25, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return problem


def _loop_config(tmp_path: Path, name: str, **overrides) -> Config:
    values = {
        "max_generations": 1,
        "mutation_mode": "diff",
        "log_dir": str(tmp_path / "runs"),
        "problem_name": name,
    }
    values.update(overrides)
    return Config(**values)


def _rows(run_dir: Path, filename: str) -> list[dict]:
    path = run_dir / filename
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_evolve_never_dispatches_a_prompt_holding_a_held_out_label(tmp_path):
    problem = _loop_problem(tmp_path, task=f"Improve x. Hidden case {HOLDOUT_LABEL}.")
    fake = _FakeLLM("<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE")
    config = _loop_config(tmp_path, "leak", prompt_holdout_labels=[HOLDOUT_LABEL])
    with patch.object(loop_module, "build_llm", return_value=fake):
        evolve(problem, config)

    assert fake.prompts == []
    run_dir = tmp_path / "runs" / "leak"
    failures = _rows(run_dir, "failure_history.jsonl")
    assert len(failures) == 1
    failure = failures[0]
    assert failure["diff_error"] == "prompt_holdout_leak"
    assert failure["error"] == "prompt_holdout_leak"
    assert failure["prompt_guard"]["action"] == "blocked"
    assert failure["prompt_guard"]["reasons"] == ["holdout_label_leak"]
    assert HOLDOUT_LABEL not in (run_dir / "failure_history.jsonl").read_text(encoding="utf-8")
    # Like a failed model call, a blocked prompt is a failure row only.
    history_text = (run_dir / "history.jsonl").read_text(encoding="utf-8")
    assert [row["generation"] for row in _rows(run_dir, "history.jsonl")] == [0]
    assert HOLDOUT_LABEL not in history_text
    assert _rows(run_dir, "llm_calls.jsonl") == []


def test_evolve_rejects_mutation_that_copies_the_format_example(tmp_path):
    fake = _FakeLLM("<<<SEARCH\nx=1\n===\ndef foo():\n    return 2\nx=2\n>>>REPLACE")
    config = _loop_config(tmp_path, "copy_reject", prompt_example_guard_mode="reject")
    with patch.object(loop_module, "build_llm", return_value=fake):
        evolve(_loop_problem(tmp_path), config)

    run_dir = tmp_path / "runs" / "copy_reject"
    assert len(fake.prompts) == 1
    failures = _rows(run_dir, "failure_history.jsonl")
    assert len(failures) == 1
    assert failures[0]["diff_error"] == "prompt_example_copy"
    assert failures[0]["error"] == "prompt_example_copy"
    guard = failures[0]["prompt_guard"]
    assert guard["policy"] == PROMPT_GUARD_POLICY
    assert guard["guard"] == "example_copy"
    assert guard["mode"] == "reject"
    assert guard["action"] == "rejected"
    assert guard["reasons"] == ["example_copy_verbatim"]
    assert [item["ref"] for item in guard["findings"]] == ["mutation_format_replace"]


def test_evolve_warn_mode_keeps_evaluating_and_records_the_copy(tmp_path):
    fake = _FakeLLM("<<<SEARCH\nx=1\n===\ndef foo():\n    return 2\nx=2\n>>>REPLACE")
    config = _loop_config(tmp_path, "copy_warn")
    with patch.object(loop_module, "build_llm", return_value=fake):
        best = evolve(_loop_problem(tmp_path), config)

    run_dir = tmp_path / "runs" / "copy_warn"
    assert _rows(run_dir, "failure_history.jsonl") == []
    generated = [row for row in _rows(run_dir, "history.jsonl") if row["generation"] == 1]
    assert len(generated) == 1
    guard = generated[0]["metadata"]["prompt_guard"]
    assert guard["mode"] == "warn"
    assert guard["action"] == "warned"
    assert guard["reasons"] == ["example_copy_verbatim"]
    assert best.fitness == pytest.approx(1.0)


def test_evolve_clean_mutation_has_no_guard_record(tmp_path):
    fake = _FakeLLM("<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE")
    with patch.object(loop_module, "build_llm", return_value=fake):
        evolve(_loop_problem(tmp_path), _loop_config(tmp_path, "clean", prompt_example_guard_mode="reject"))
    generated = [
        row for row in _rows(tmp_path / "runs" / "clean", "history.jsonl") if row["generation"] == 1
    ]
    assert "prompt_guard" not in generated[0]["metadata"]
