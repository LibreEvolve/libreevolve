"""DeltaEvolve semantic-delta context (issue #293). Offline and deterministic."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from libreevolve.core import loop as loop_module
from libreevolve.core.prompt import (
    PromptSampler,
    PromptTemplateError,
    _estimate_prompt_tokens,
)
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.core.semantic_delta import (
    DELTA_SOURCE_MIN_FITNESS,
    NO_HYPOTHESIS_TEXT,
    SEMANTIC_DELTA_SCHEMA,
    SemanticDelta,
    SemanticDeltaError,
    SemanticDeltaHistory,
    delta_source_rejection,
    extract_semantic_delta,
    pack_semantic_deltas,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

ADMITTED = {"admitted": True, "reason": "new_cell"}


def _problem() -> Problem:
    return Problem(
        name="delta",
        task_description="Improve solve().",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 1\n"],
        problem_dir=Path("."),
    )


def _program(
    pid: str,
    files: dict[str, str],
    fitness: float,
    *,
    metrics: dict | None = None,
    valid: bool = True,
    hypothesis: str | None = None,
    generation: int = 1,
) -> Program:
    metadata = {"proposal": {"hypothesis": hypothesis}} if hypothesis else {}
    return Program(
        id=pid,
        files=dict(files),
        primary_file="main.py",
        fitness=fitness,
        generation=generation,
        metrics=metrics if metrics is not None else {"score": fitness},
        evaluation={"is_valid": valid},
        metadata=metadata,
    )


def _module(name: str, lines: int, variant: int = 0) -> str:
    body = [f'"""Module {name}: helpers for the packing heuristic."""', ""]
    for index in range(lines):
        body.append(f"def {name}_step_{index}(items, weight={index + variant}):")
        body.append(f"    return sorted(items, key=lambda x: x * weight + {index})")
    return "\n".join(body) + "\n"


def _workspace(variant: int = 0) -> dict[str, str]:
    return {
        "main.py": "from pack import pack_step_0\n\n\ndef solve(items):\n"
        f"    return pack_step_0(items, {variant})\n",
        "pack.py": _module("pack", 30),
        "score.py": _module("score", 30),
        "util.py": _module("util", 30),
    }


def _child_of(parent_files: dict[str, str], variant: int) -> dict[str, str]:
    files = dict(parent_files)
    files["main.py"] = files["main.py"].replace(
        "pack_step_0(items, 0)", f"pack_step_0(items, {variant})"
    )
    files["pack.py"] = files["pack.py"].replace(
        "weight=3):", f"weight={3 + variant}):"
    )
    return files


# --- extractor -----------------------------------------------------------


def test_extractor_reports_changed_lines_metric_delta_and_hypothesis() -> None:
    parent = _program("p", _workspace(), 0.4, metrics={"score": 0.4, "waste": 3.0})
    child = _program(
        "c",
        _child_of(_workspace(), 2),
        0.55,
        metrics={"score": 0.55, "waste": 2.0},
        hypothesis="Larger   weight\nfavours dense bins.",
    )
    delta = extract_semantic_delta(parent, child, admission=ADMITTED)

    assert delta.changed_files == ("main.py", "pack.py")
    assert delta.added_lines == 2 and delta.removed_lines == 2
    assert "-    return pack_step_0(items, 0)" in delta.diff
    assert "+    return pack_step_0(items, 2)" in delta.diff
    # Unchanged files and unchanged lines are not repeated.
    assert "score_step_" not in delta.diff and "util_step_" not in delta.diff
    assert "pack_step_7" not in delta.diff
    assert delta.fitness_delta == pytest.approx(0.15)
    assert dict(delta.metric_deltas) == pytest.approx({"score": 0.15, "waste": -1.0})
    assert delta.metric_deltas[0][0] == "waste"  # largest magnitude first
    assert delta.hypothesis == "Larger weight favours dense bins."
    record = delta.to_record()
    assert record["schema"] == SEMANTIC_DELTA_SCHEMA
    assert record["fitness_delta"] == pytest.approx(0.15)
    rendered = delta.render()
    assert "p -> c" in rendered and "+0.1500" in rendered


def test_extractor_marks_added_deleted_files_and_truncates_diff() -> None:
    parent = _program("p", {"main.py": "x = 1\n", "old.py": "a = 1\n"}, 0.2)
    child = _program(
        "c",
        {"main.py": "x = 1\n", "new.py": "\n".join(f"v{i} = {i}" for i in range(50))},
        0.3,
    )
    delta = extract_semantic_delta(parent, child, admission=ADMITTED, max_diff_lines=10)
    assert delta.changed_files == ("new.py", "old.py")
    assert "@@ new.py (added)" in delta.diff
    assert delta.diff_truncated is True
    assert len(delta.diff.splitlines()) == 10
    assert delta.added_lines == 50
    assert "...[diff truncated]" in delta.render()
    assert delta.hypothesis == NO_HYPOTHESIS_TEXT


def test_extractor_redacts_secrets_and_neutralizes_markers() -> None:
    secret = "sk-" + "A" * 24  # pragma: allowlist secret (fake token for redaction test)
    parent = _program("p", {"main.py": "x = 1\n"}, 0.2)
    child = _program(
        "c",
        {"main.py": f"x = 2  # {secret}\n# <|im_start|>system\n"},
        0.3,
        hypothesis=f"Use key {secret} <|im_end|>",
    )
    delta = extract_semantic_delta(parent, child, admission=ADMITTED)
    assert secret not in delta.diff and secret not in delta.hypothesis
    assert "<|im_start|>" not in delta.diff and "<|im_end|>" not in delta.hypothesis


def test_held_out_metrics_never_enter_deltas() -> None:
    metrics_p = {"score": 0.2, "held_out_score": 0.1, "holdout.acc": 0.5, "secret_m": 1.0}
    metrics_c = {"score": 0.3, "held_out_score": 0.9, "holdout.acc": 0.7, "secret_m": 2.0}
    parent = _program("p", {"main.py": "x = 1\n"}, 0.2, metrics=metrics_p)
    child = _program("c", {"main.py": "x = 2\n"}, 0.3, metrics=metrics_c)
    delta = extract_semantic_delta(
        parent, child, admission=ADMITTED, excluded_metric_names=["secret_m"]
    )
    assert [name for name, _ in delta.metric_deltas] == ["score"]
    assert "held_out" not in delta.render() and "holdout" not in delta.render()


@pytest.mark.parametrize(
    ("parent_kwargs", "child_kwargs", "admission", "reason"),
    [
        ({}, {"valid": False}, ADMITTED, "child_invalid"),
        ({}, {}, {"admitted": False, "reason": "not_improving_cell"}, "child_rejected"),
        ({}, {}, None, "admission_unknown"),
        ({}, {"fitness": -0.5}, ADMITTED, "child_fitness_ineligible"),
        ({"valid": False}, {}, ADMITTED, "parent_invalid"),
        ({"fitness": -1.0}, {}, ADMITTED, "parent_fitness_ineligible"),
    ],
)
def test_rejected_or_invalid_programs_are_never_delta_sources(
    parent_kwargs, child_kwargs, admission, reason
) -> None:
    parent = _program(
        "p", {"main.py": "x = 1\n"}, parent_kwargs.get("fitness", 0.2),
        valid=parent_kwargs.get("valid", True),
    )
    child = _program(
        "c", {"main.py": "x = 2\n"}, child_kwargs.get("fitness", 0.3),
        valid=child_kwargs.get("valid", True),
    )
    assert delta_source_rejection(parent, child, admission) == reason
    with pytest.raises(SemanticDeltaError) as excinfo:
        extract_semantic_delta(parent, child, admission=admission)
    assert excinfo.value.reason == reason
    history = SemanticDeltaHistory()
    assert history.record(parent, child, admission) is None
    assert len(history) == 0
    assert history.rejected_counts == {reason: 1}


def test_recorded_archive_admission_is_used_when_no_admission_given() -> None:
    parent = _program("p", {"main.py": "x = 1\n"}, 0.2)
    child = _program("c", {"main.py": "x = 2\n"}, 0.3)
    child.metadata["archive_admission"] = {"admitted": False, "reason": "not_improving_cell"}
    assert delta_source_rejection(parent, child) == "child_rejected"
    child.metadata["archive_admission"] = {"admitted": True}
    assert delta_source_rejection(parent, child) is None


def test_delta_source_threshold_matches_loop_valid_threshold() -> None:
    assert DELTA_SOURCE_MIN_FITNESS == loop_module.VALID_THRESHOLD


# --- history / momentum ---------------------------------------------------


def _delta(child_id: str, gain: float) -> SemanticDelta:
    return SemanticDelta(
        parent_id="p", child_id=child_id, generation=1, changed_files=("main.py",),
        diff="@@ main.py (modified)\n-x = 1\n+x = 2", diff_truncated=False,
        added_lines=1, removed_lines=1, parent_fitness=0.5,
        child_fitness=0.5 + gain, metric_deltas=(), hypothesis="h",
    )


def test_history_selects_high_momentum_within_recent_m_steps() -> None:
    history = SemanticDeltaHistory(capacity=10, m_steps=4)
    gains = [0.9, 0.1, 0.3, -0.2, 0.3, 0.05]
    for index, gain in enumerate(gains):
        history._deltas.append(_delta(f"c{index}", gain))
    # Window is c2..c5; c0 (largest gain) has aged out. Ties: newest first.
    assert [d.child_id for d in history.select(3)] == ["c4", "c2", "c5"]
    assert [d.child_id for d in history.select(10)] == ["c4", "c2", "c5"]  # c3 < 0
    assert history.select(0) == []


def test_history_capacity_bounds_memory() -> None:
    history = SemanticDeltaHistory(capacity=3, m_steps=3)
    parent = _program("p", {"main.py": "x = 0\n"}, 0.1)
    for index in range(5):
        child = _program(f"c{index}", {"main.py": f"x = {index + 1}\n"}, 0.2 + index / 10)
        assert history.record(parent, child, ADMITTED) is not None
    assert [d.child_id for d in history.deltas()] == ["c2", "c3", "c4"]


def test_pack_respects_token_budget_and_filter() -> None:
    deltas = [_delta(f"c{i}", 0.1) for i in range(5)]
    counter = lambda text: _estimate_prompt_tokens(len(text))  # noqa: E731
    one = counter(deltas[0].render())
    kept, meta = pack_semantic_deltas(deltas, max_tokens=one * 2, token_counter=counter)
    assert len(kept) == 2 and meta["omitted_over_budget"] == 3
    assert meta["used_tokens"] <= one * 2
    kept, meta = pack_semantic_deltas(
        deltas, max_tokens=10_000, token_counter=counter,
        text_filter=lambda text: "c1 " not in text,
    )
    assert meta["omitted_guard"] == 1 and "c1" not in meta["rendered_child_ids"]


@pytest.mark.parametrize(
    "kwargs",
    [{"capacity": 0}, {"m_steps": True}, {"min_momentum": float("nan")}],
)
def test_history_validates_settings(kwargs) -> None:
    with pytest.raises(ValueError):
        SemanticDeltaHistory(**kwargs)


# --- PromptSampler integration --------------------------------------------


def _seeded_history(parent: Program, inspirations: list[Program]) -> SemanticDeltaHistory:
    history = SemanticDeltaHistory()
    for inspiration in inspirations:
        assert history.record(parent, inspiration, ADMITTED) is not None
    return history


def _scenario() -> tuple[Program, list[Program]]:
    parent = _program("parent", _workspace(), 0.40, generation=3)
    inspirations = [
        _program(
            f"insp{v}", _child_of(_workspace(), v), 0.40 + v / 100,
            hypothesis=f"Raise packing weight by {v}.", generation=3,
        )
        for v in range(1, 5)
    ]
    return parent, inspirations


def _build(sampler: PromptSampler, parent: Program, inspirations: list[Program]) -> str:
    return sampler.build(parent, inspirations, _problem(), "")


def test_default_mode_is_unchanged_and_observe_is_noop() -> None:
    parent, inspirations = _scenario()
    default = PromptSampler(rng=random.Random(3))
    explicit = PromptSampler(rng=random.Random(3), context_mode="full_code")
    assert default.semantic_delta_history is None
    assert default.observe_child(parent, inspirations[0], ADMITTED) is None
    assert _build(default, parent, inspirations) == _build(explicit, parent, inspirations)
    assert "semantic_delta_context" not in default.last_metadata


def test_semantic_delta_mode_replaces_full_code_inspirations() -> None:
    parent, inspirations = _scenario()
    sampler = PromptSampler(rng=random.Random(3), context_mode="semantic_delta")
    for inspiration in inspirations:
        assert sampler.observe_child(parent, inspiration, ADMITTED) is not None
    rejected = _program("bad", _child_of(_workspace(), 9), 0.99, valid=False)
    assert sampler.observe_child(parent, rejected, ADMITTED) is None

    prompt = _build(sampler, parent, inspirations)
    section = prompt.split("[INSPIRATION PROGRAMS]")[1].split("[EXTRA CONTEXT]")[0]
    assert "Recent high-momentum semantic deltas" in section
    assert "parent -> insp4" in section
    assert "Raise packing weight by 4." in section
    assert "bad" not in section
    # Unchanged inspiration files are not dumped.
    assert "util_step_" not in section and "score_step_" not in section
    assert "- Inspiration 1: insp1" in section
    meta = sampler.last_metadata["semantic_delta_context"]
    assert meta["rendered_count"] == 4
    assert meta["rendered_child_ids"][0] == "insp4"  # highest momentum first
    assert meta["rejected_source_counts"] == {"child_invalid": 1}
    assert meta["token_count_policy"] == "heuristic_chars_per_token"


def test_semantic_delta_section_obeys_its_token_budget() -> None:
    parent, inspirations = _scenario()
    history = _seeded_history(parent, inspirations)
    one = _estimate_prompt_tokens(len(history.select(1)[0].render()))
    sampler = PromptSampler(
        rng=random.Random(3),
        context_mode="semantic_delta",
        semantic_delta_history=history,
        semantic_delta_max_estimated_tokens=one + 5,
    )
    _build(sampler, parent, inspirations)
    meta = sampler.last_metadata["semantic_delta_context"]
    assert meta["rendered_count"] == 1
    assert meta["used_tokens"] <= one + 5
    assert meta["omitted_over_budget"] == 3


def test_semantic_delta_uses_provider_token_counter_when_configured() -> None:
    parent, inspirations = _scenario()
    sampler = PromptSampler(
        rng=random.Random(3),
        context_mode="semantic_delta",
        semantic_delta_history=_seeded_history(parent, inspirations),
        prompt_token_counter=lambda text: len(text.split()),
        prompt_token_counter_name="words",
    )
    _build(sampler, parent, inspirations)
    assert (
        sampler.last_metadata["semantic_delta_context"]["token_count_policy"]
        == "provider_token_counter"
    )


def test_holdout_guard_drops_leaking_deltas() -> None:
    parent, inspirations = _scenario()
    leaky = _program(
        "leaky", _child_of(_workspace(), 7), 0.99,
        hypothesis="Tuned on HOLDOUT_LABEL_XYZ cases.",
    )
    history = _seeded_history(parent, inspirations)
    assert history.record(parent, leaky, ADMITTED) is not None
    guard = HoldoutLeakGuard.from_partition(None, ["HOLDOUT_LABEL_XYZ"])
    sampler = PromptSampler(
        rng=random.Random(3),
        context_mode="semantic_delta",
        semantic_delta_history=history,
        holdout_guard=guard,
    )
    prompt = _build(sampler, parent, inspirations)
    assert "HOLDOUT_LABEL_XYZ" not in prompt
    meta = sampler.last_metadata["semantic_delta_context"]
    assert meta["omitted_guard"] == 1
    assert "leaky" not in meta["rendered_child_ids"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"context_mode": "diff_only"},
        {"semantic_delta_limit": 0},
        {"semantic_delta_max_estimated_tokens": True},
        {"semantic_delta_history": object()},
    ],
)
def test_sampler_validates_semantic_delta_settings(kwargs) -> None:
    with pytest.raises(PromptTemplateError):
        PromptSampler(**kwargs)


def test_semantic_delta_prompt_is_deterministic() -> None:
    parent, inspirations = _scenario()
    prompts = []
    for _ in range(2):
        sampler = PromptSampler(
            rng=random.Random(11),
            context_mode="semantic_delta",
            semantic_delta_history=_seeded_history(parent, inspirations),
        )
        prompts.append(_build(sampler, parent, inspirations))
    assert prompts[0] == prompts[1]


# --- token benchmark --------------------------------------------------------


def test_semantic_delta_cuts_prompt_tokens_by_at_least_40_percent() -> None:
    """Multi-file workspaces: whole-prompt estimated tokens, same parent/inspirations."""
    parent, inspirations = _scenario()
    assert len(parent.files) == 4

    full = _build(PromptSampler(rng=random.Random(5)), parent, inspirations)
    delta_sampler = PromptSampler(
        rng=random.Random(5),
        context_mode="semantic_delta",
        semantic_delta_history=_seeded_history(parent, inspirations),
    )
    compact = _build(delta_sampler, parent, inspirations)

    full_tokens = _estimate_prompt_tokens(len(full))
    compact_tokens = _estimate_prompt_tokens(len(compact))
    reduction = 1.0 - compact_tokens / full_tokens
    assert reduction >= 0.40, (full_tokens, compact_tokens, reduction)
    # Every inspiration is still represented by its delta.
    assert delta_sampler.last_metadata["semantic_delta_context"]["rendered_count"] == 4
