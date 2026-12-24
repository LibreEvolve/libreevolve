"""Characterization tests: default prompts stay byte-identical (issue #246).

The golden digests below were produced by the ``origin/main`` prompt code
before section-budget reporting, protected notices and the failure-memory
render pass were added. A default sampler, or one whose budget never binds,
must keep producing exactly these bytes.
"""

from __future__ import annotations

import hashlib
import random
from pathlib import Path

import pytest

from libreevolve.core.prompt import (
    PROMPT_CONTEXT_POLICY_SCHEMA,
    PromptSampler,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

_GOLDEN = {
    "diff": (
        2126,
        "cd12637eba61de81e5bc8e1fb8ed95ab2a5f1e539bf3549ce348131eb3ef85fb",  # pragma: allowlist secret (golden SHA-256)
    ),
    "full": (
        2251,
        "0cb227c5e5f49fc331a11b1f5e075b8c285a69fbe1523bab5cbb8bc02bbc9793",  # pragma: allowlist secret (golden SHA-256)
    ),
}


def _problem() -> Problem:
    return Problem(
        name="golden",
        task_description="Improve solve().",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 1\n"],
        problem_dir=Path("."),
        context_files={"notes.md": "Keep solve() pure.\n"},
    )


def _render(mode: str, **sampler_kwargs) -> tuple[str, PromptSampler]:
    sampler = PromptSampler(rng=random.Random(7), **sampler_kwargs)
    parent = Program(
        id="parent",
        code="def solve():\n    return 1\n",
        fitness=0.25,
        metrics={"score": 0.25},
    )
    inspiration = Program(
        id="i1",
        code="def solve():\n    return 2\n",
        fitness=0.5,
        metrics={"score": 0.5},
    )
    prompt = sampler.build(
        parent,
        [inspiration],
        _problem(),
        extra_context="Prefer small edits.",
        mutation_mode=mode,
    )
    return prompt, sampler


@pytest.mark.parametrize("mode", sorted(_GOLDEN))
def test_default_prompt_is_byte_identical_to_golden(mode):
    prompt, sampler = _render(mode)

    expected_chars, expected_sha = _GOLDEN[mode]
    assert len(prompt) == expected_chars
    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == expected_sha
    assert sampler.last_metadata["prompt_sha256"] == expected_sha
    assert "protected_notices" not in sampler.last_metadata
    assert sampler.last_metadata["section_budget"]["packing_status"] == "not_configured"
    assert (
        sampler.last_metadata["prompt_context_policy"]["schema"]
        == PROMPT_CONTEXT_POLICY_SCHEMA
    )


@pytest.mark.parametrize("mode", sorted(_GOLDEN))
@pytest.mark.parametrize(
    "budget",
    [
        {"max_prompt_chars": 100_000},
        {"max_prompt_estimated_tokens": 50_000},
        {"max_prompt_chars": 100_000, "max_prompt_estimated_tokens": 50_000},
    ],
)
def test_non_binding_budget_keeps_default_prompt_bytes(mode, budget):
    prompt, sampler = _render(mode, **budget)

    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == _GOLDEN[mode][1]
    assert sampler.last_metadata["truncated"] is False
    assert sampler.last_metadata["section_budget"]["packing_status"] == "within_budget"
    assert sampler.last_metadata["section_budget"]["packing"]["decisions"] == []


def test_binding_budget_changes_prompt_deterministically():
    first, _ = _render("diff", max_prompt_chars=1200)
    second, _ = _render("diff", max_prompt_chars=1200)

    assert first == second
    assert len(first) <= 1200
    assert hashlib.sha256(first.encode("utf-8")).hexdigest() != _GOLDEN["diff"][1]
