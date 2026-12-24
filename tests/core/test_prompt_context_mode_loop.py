"""Config-selected prompt context mode wired through evolve() (issue #595).

Offline: a scripted fake LLM records every prompt; no provider is called.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from tests.core.test_cross_gen_lookahead import RESPONSES, _run_config
from tests.core.test_loop_characterization import _FakeLLM, _problem

DELTA_HEADER = "Recent high-momentum semantic deltas"


class _PromptRecordingLLM(_FakeLLM):
    def __init__(self) -> None:
        super().__init__(responses=RESPONSES)
        self.prompts: list[str] = []

    def generate(self, prompt, role="mutation"):
        self.prompts.append(prompt)
        return super().generate(prompt, role=role)


def _evolve(tmp_path: Path, name: str, **overrides) -> tuple[list[str], Path]:
    work = tmp_path / name
    problem = _problem(work)
    config = _run_config(work, name, **overrides)
    llm = _PromptRecordingLLM()
    with patch.object(loop_module, "build_llm", return_value=llm):
        loop_module.evolve(problem, config)
    return llm.prompts, work / "runs" / name


def _manifest_config(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["config"]


def _delta_prompts(prompts: list[str]) -> list[str]:
    return [p for p in prompts if DELTA_HEADER in p and "--- Delta " in p]


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"async_generation_window": 2},
        {"async_candidate_evaluation": True, "async_evaluator_workers": 2},
    ],
    ids=["serial", "lookahead", "async_evaluation_window"],
)
def test_semantic_delta_mode_packs_admitted_deltas_into_later_prompts(tmp_path, overrides):
    prompts, run_dir = _evolve(
        tmp_path,
        "semantic",
        prompt_context_mode="semantic_delta",
        semantic_delta_max_entries=2,
        **overrides,
    )
    assert prompts, "evolve() made no mutation calls"
    # The first prompt precedes any admission, so it has no deltas yet.
    assert DELTA_HEADER in prompts[0]
    assert "(no admitted deltas yet)" in prompts[0]
    packed = _delta_prompts(prompts)
    assert packed, "no prompt carried a packed admitted delta"
    # The 1.0 child of the 0.25 seed is the highest-momentum delta (x=1 -> x=2).
    assert any("+x=2" in p for p in packed)
    assert all(p.count("--- Delta ") <= 2 for p in packed)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if overrides.get("async_candidate_evaluation"):
        window = manifest["runtime"]["async_evaluation_window"]
        assert window.get("enabled", True) is True and "fallback_reason" not in window
    config = manifest["config"]
    assert config["prompt_context_mode"] == "semantic_delta"
    assert config["semantic_delta_max_entries"] == 2


def test_default_mode_keeps_full_code_prompts_and_manifest_keys(tmp_path):
    prompts, run_dir = _evolve(tmp_path, "default")
    assert prompts
    assert not any(DELTA_HEADER in p for p in prompts)
    config = _manifest_config(run_dir)
    assert "prompt_context_mode" not in config
    assert "semantic_delta_max_entries" not in config

