"""Depth-refinement vs breadth-exploration instruction variants (issue #368).

Offline coverage of variant validation, golden prompts and the optional
per-proposal selector in ``evolve``.
"""

from __future__ import annotations

import hashlib
import random
from pathlib import Path
from unittest.mock import patch

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.meta_prompt import PromptDatabase, PromptProgram
from libreevolve.core.prompt import (
    CROSSOVER_INSTRUCTIONS,
    DEFAULT_TEMPLATE,
    PROMPT_CONTEXT_POLICY_MUTATION_INSTRUCTION_VARIANTS,
    PROMPT_SAMPLING_STRATEGIES,
    PromptInstructionVariantError,
    PromptSampler,
    PromptTemplateError,
    mutation_instruction_variant_guidance,
    select_mutation_instruction_variant,
    validate_configured_prompt_template_semantics,
    validate_prompt_context_policy,
)
from libreevolve.core import prompt_context_policy as policy_module
from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.population.program import Program
from tests.core.test_loop_characterization import _rows
from tests.core.test_prompt_characterization import _GOLDEN, _problem
from tests.core.test_prompt_context_mode_loop import _evolve, _manifest_config

VARIANTS = ("default", "minimal", "exploratory", "depth_refinement", "crossover")
MODES = ("diff", "full")

# (chars, sha256) of the whole rendered prompt for the #246 golden fixture.
_VARIANT_GOLDEN = {
    ("minimal", "diff"): (
        1397,
        "a0ac8ef4ada854452943c69f3ec5517c7b3e769304af8a7edd0fdc48c3c27a27",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("minimal", "full"): (
        1479,
        "055ed9c3a457156ea181b7f356ffce7ab19d4af1c4913b852a8db7196d4877a9",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("exploratory", "diff"): (
        2412,
        "f6c783966a4bdb7d426fdcc94ba34839ef11cdae86bfe7461bdde8179545e8ab",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("exploratory", "full"): (
        2536,
        "b4af943214884ba05a6af58e61fdb45965357eefdf48790e7cb2bab6a9c06103",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("depth_refinement", "diff"): (
        2391,
        "ea9d1e9bdf45b41b0e2be1dded0f9881f1f80ec65c185510a49ef912dbd4058b",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("depth_refinement", "full"): (
        2514,
        "3189230bac3399e3262903cb46cded14b83dd9d5d7e11890908741c69472a809",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("crossover", "diff"): (
        2320,
        "11f99786ddde3f20ce4298cff009fbfeb46a451dfa5e5914c7bcbc13fcdac77c",  # pragma: allowlist secret (golden SHA-256)
    ),
    ("crossover", "full"): (
        2445,
        "faedf3e330a4c96765f29f5ff6b593fc39ffd7d010547b6da488ca81d87fa6a1",  # pragma: allowlist secret (golden SHA-256)
    ),
}

_EXPECTED_GUIDANCE = {
    ("exploratory", "diff"): (
        "Explore breadth: consider a new global structure, algorithm, or "
        "decomposition rather than a local tweak of the current approach.\n"
        "Prefer a coherent higher-upside change when the evidence supports it; "
        "include all matching helpers, imports, files, and topology edits in the "
        "same response.\n"
    ),
    ("exploratory", "full"): (
        "Explore breadth: consider a new global structure, algorithm, or "
        "decomposition rather than a local tweak of the current approach.\n"
        "Prefer a coherent higher-upside change when the evidence supports it; "
        "include all matching helpers, imports, files, and block updates in the "
        "same response.\n"
    ),
    ("depth_refinement", "diff"): (
        "Refine in depth: treat the current program as near-optimal, keep its "
        "overall structure, and make a precise local improvement such as tighter "
        "constants, vectorization, or algebraic simplification of hot paths.\n"
        "Prefer a few small SEARCH/REPLACE edits over a rewrite.\n"
    ),
    ("depth_refinement", "full"): (
        "Refine in depth: treat the current program as near-optimal, keep its "
        "overall structure, and make a precise local improvement such as tighter "
        "constants, vectorization, or algebraic simplification of hot paths.\n"
        "Change only the blocks or files the refinement needs.\n"
    ),
    ("crossover", "diff"): (
        "Recombine: if a CROSSOVER PARTNER section is shown, merge the "
        "complementary working mechanisms of both parents into the current "
        "program; otherwise combine strengths of the inspiration programs.\n"
    ),
}
_EXPECTED_GUIDANCE[("crossover", "full")] = _EXPECTED_GUIDANCE[("crossover", "diff")]


def _parent() -> Program:
    return Program(
        id="parent",
        code="def solve():\n    return 1\n",
        fitness=0.25,
        metrics={"score": 0.25},
    )


def _inspiration() -> Program:
    return Program(
        id="i1",
        code="def solve():\n    return 2\n",
        fitness=0.5,
        metrics={"score": 0.5},
    )


def _render(
    mode: str,
    variant: str | None,
    *,
    extra_context: str = "Prefer small edits.",
    crossover_partner: Program | None = None,
    **sampler_kwargs,
) -> tuple[str, PromptSampler]:
    sampler = PromptSampler(rng=random.Random(7), **sampler_kwargs)
    context_policy = (
        None if variant is None else {"mutation_instruction_variant": variant}
    )
    prompt = sampler.build(
        _parent(),
        [_inspiration()],
        _problem(),
        extra_context=extra_context,
        mutation_mode=mode,
        context_policy=context_policy,
        crossover_partner=crossover_partner,
    )
    return prompt, sampler


def _digest(text: str) -> tuple[int, str]:
    return len(text), hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_variant_set_is_the_issue_contract():
    assert PROMPT_CONTEXT_POLICY_MUTATION_INSTRUCTION_VARIANTS == frozenset(VARIANTS)
    assert PROMPT_SAMPLING_STRATEGIES == frozenset({"explore", "exploit"})


@pytest.mark.parametrize("variant", VARIANTS)
def test_context_policy_accepts_each_variant(variant):
    policy = validate_prompt_context_policy({"mutation_instruction_variant": variant})
    assert policy["mutation_instruction_variant"] == variant


@pytest.mark.parametrize("variant", VARIANTS)
def test_prompt_database_accepts_each_variant_and_replays_it(tmp_path, variant):
    validate_configured_prompt_template_semantics(DEFAULT_TEMPLATE, semantic_policy="alphaevolve")
    database = PromptDatabase(tmp_path, seed_semantic_policy="alphaevolve")
    added = database.add(
        PromptProgram(
            template=DEFAULT_TEMPLATE,
            context_policy={"mutation_instruction_variant": variant},
            id=f"variant-{variant.replace('_', '-')}",
        )
    )
    assert added.context_policy["mutation_instruction_variant"] == variant

    replayed = {program.id: program for program in PromptDatabase(tmp_path).all()}
    assert replayed[added.id].context_policy["mutation_instruction_variant"] == variant


@pytest.mark.parametrize("variant", ["", "Default", "depth-refinement", "breadth", 1, None])
def test_unknown_variant_raises_typed_error(variant):
    with pytest.raises(PromptInstructionVariantError) as excinfo:
        validate_prompt_context_policy({"mutation_instruction_variant": variant})
    assert isinstance(excinfo.value, PromptTemplateError)
    assert "mutation_instruction_variant must be one of" in str(excinfo.value)
    with pytest.raises(PromptInstructionVariantError):
        mutation_instruction_variant_guidance(variant, "diff")


def test_unknown_variant_is_rejected_by_prompt_database(tmp_path):
    with pytest.raises(PromptInstructionVariantError):
        PromptProgram(
            template=DEFAULT_TEMPLATE,
            context_policy={"mutation_instruction_variant": "deep"},
            id="variant-deep",
        )


@pytest.mark.parametrize("mode", MODES)
def test_default_variant_is_byte_identical_to_246_golden(mode):
    implicit, _ = _render(mode, None)
    explicit, sampler = _render(mode, "default")
    assert implicit == explicit
    assert _digest(explicit) == _GOLDEN[mode]
    assert sampler.last_metadata["prompt_sha256"] == _GOLDEN[mode][1]


@pytest.mark.parametrize(("variant", "mode"), sorted(_VARIANT_GOLDEN))
def test_new_variant_prompts_are_pinned(variant, mode):
    prompt, _ = _render(mode, variant)
    assert _digest(prompt) == _VARIANT_GOLDEN[(variant, mode)]


@pytest.mark.parametrize(("variant", "mode"), sorted(_EXPECTED_GUIDANCE))
def test_variant_guidance_text_is_pinned_and_rendered(variant, mode):
    guidance = mutation_instruction_variant_guidance(variant, mode)
    assert guidance == _EXPECTED_GUIDANCE[(variant, mode)]
    prompt, _ = _render(mode, variant)
    assert guidance in prompt
    # The guidance sits before the shared edit-consistency rule.
    assert prompt.index(guidance) < prompt.index("Keep all proposed edits consistent")


@pytest.mark.parametrize("mode", MODES)
def test_default_and_minimal_add_no_guidance(mode):
    assert mutation_instruction_variant_guidance("default", mode) == ""
    assert mutation_instruction_variant_guidance("minimal", mode) == ""


def test_depth_and_breadth_variants_differ_in_intent():
    depth, _ = _render("diff", "depth_refinement")
    breadth, _ = _render("diff", "exploratory")
    assert "near-optimal" in depth and "near-optimal" not in breadth
    assert "new global structure" in breadth and "new global structure" not in depth
    for word in ("tighter constants", "vectorization", "algebraic simplification"):
        assert word in depth


def test_crossover_variant_aligns_with_partner_section_without_duplicating_it():
    partner = Program(
        id="partner",
        code="def solve():\n    return 3\n",
        fitness=0.4,
        metrics={"score": 0.4},
    )
    prompt, sampler = _render("diff", "crossover", crossover_partner=partner)
    assert "[CROSSOVER PARTNER - normalized fitness:" in prompt
    assert prompt.count(CROSSOVER_INSTRUCTIONS) == 1
    assert mutation_instruction_variant_guidance("crossover", "diff") in prompt
    assert sampler.last_metadata["crossover_context"]["rendered"] is True
    # The variant line never restates the partner section's own instructions.
    assert CROSSOVER_INSTRUCTIONS not in mutation_instruction_variant_guidance(
        "crossover", "diff"
    )


def test_variant_is_recorded_in_prompt_context_policy_metadata():
    _, sampler = _render("diff", "depth_refinement")
    policy = sampler.last_metadata["prompt_context_policy"]
    assert policy["mutation_instruction_variant"] == "depth_refinement"


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("mode", MODES)
def test_each_variant_passes_the_holdout_guard(variant, mode):
    guard = HoldoutLeakGuard.from_partition(None, labels=("hidden_case_label",))
    prompt, _ = _render(mode, variant, holdout_guard=guard)
    assert "hidden_case_label" not in prompt


@pytest.mark.parametrize("variant", VARIANTS)
def test_holdout_guard_still_fails_closed_for_each_variant(variant):
    guard = HoldoutLeakGuard.from_partition(None, labels=("hidden_case_label",))
    with pytest.raises(PromptLeakError):
        _render(
            "diff",
            variant,
            extra_context="Look at hidden_case_label.",
            holdout_guard=guard,
        )


@pytest.mark.parametrize(
    ("strategy", "elite", "crossover", "expected"),
    [
        ("explore", False, False, "exploratory"),
        ("explore", True, False, "exploratory"),
        ("exploit", True, False, "depth_refinement"),
        ("exploit", False, False, "default"),
        ("explore", False, True, "crossover"),
        ("exploit", True, True, "crossover"),
    ],
)
def test_selector_maps_sampling_strategy_to_variant(strategy, elite, crossover, expected):
    variant = select_mutation_instruction_variant(
        strategy, parent_is_elite=elite, has_crossover_partner=crossover
    )
    assert variant == expected
    assert variant in PROMPT_CONTEXT_POLICY_MUTATION_INSTRUCTION_VARIANTS


def test_selector_defaults_to_non_elite_without_partner():
    assert select_mutation_instruction_variant("exploit") == "default"
    assert select_mutation_instruction_variant("explore") == "exploratory"


@pytest.mark.parametrize("strategy", ["mixed", "EXPLORE", "", None, 0])
def test_selector_rejects_unknown_strategy(strategy):
    with pytest.raises(PromptInstructionVariantError, match="sampling strategy"):
        select_mutation_instruction_variant(strategy)


@pytest.mark.parametrize("flag", ["parent_is_elite", "has_crossover_partner"])
def test_selector_rejects_non_boolean_flags(flag):
    with pytest.raises(PromptInstructionVariantError, match=flag):
        select_mutation_instruction_variant("exploit", **{flag: 1})


def test_selector_and_rendering_are_deterministic():
    for strategy in ("explore", "exploit"):
        for elite in (False, True):
            picks = {
                select_mutation_instruction_variant(strategy, parent_is_elite=elite)
                for _ in range(5)
            }
            assert len(picks) == 1
    for variant in VARIANTS:
        for mode in MODES:
            first, _ = _render(mode, variant)
            second, _ = _render(mode, variant)
            assert first == second


@pytest.mark.parametrize("value", [1, "true", None])
def test_adaptive_instruction_variant_requires_boolean(value: object) -> None:
    with pytest.raises(ConfigError, match="adaptive_instruction_variant"):
        Config(adaptive_instruction_variant=value)


@pytest.mark.parametrize("strategy", ["explore", "exploit", "mixed"])
def test_loop_adapts_each_prompt_to_the_parent_draw(tmp_path: Path, strategy: str) -> None:
    prompts, run_dir = _evolve(
        tmp_path, strategy, adaptive_instruction_variant=True,
        parent_selection_strategy=strategy, explore_ratio=0.5,
    )
    assert _manifest_config(run_dir)["adaptive_instruction_variant"] is True
    proposals = [
        row["metadata"] for row in _rows(run_dir, "history.jsonl") if row["generation"]
    ]
    assert len(prompts) == len(proposals) == 6
    draws = {meta["parent_selection"]["strategy"] for meta in proposals}
    assert draws == ({"explore", "exploit"} if strategy == "mixed" else {strategy})
    for prompt, meta in zip(prompts, proposals, strict=True):
        draw = meta["parent_selection"]["strategy"]
        expected = "exploratory" if draw == "explore" else "depth_refinement"
        policy = meta["prompt_diagnostics"]["prompt_context_policy"]
        assert policy["mutation_instruction_variant"] == expected
        assert _EXPECTED_GUIDANCE[expected, "diff"] in prompt
    # Adaptation must not change the template arm that receives the reward.
    (stored,) = PromptDatabase(run_dir).all()
    assert stored.context_policy["mutation_instruction_variant"] == "default"
    assert {meta["prompt_program_id"] for meta in proposals} == {stored.id}


@pytest.mark.parametrize(
    "settings",
    [
        {"parent_selection_strategy": "exploit"},
        {"parent_selection_strategy": "visit_balanced", "adaptive_instruction_variant": True},
    ],
)
def test_loop_keeps_default_instructions_without_an_adaptive_draw(
    tmp_path: Path, settings: dict[str, object]
) -> None:
    prompts, run_dir = _evolve(
        tmp_path, "unchanged", max_generations=1, proposals_per_generation=1, **settings
    )
    if "adaptive_instruction_variant" not in settings:
        assert "adaptive_instruction_variant" not in _manifest_config(run_dir)
    (prompt,) = prompts
    assert "Explore breadth:" not in prompt and "Refine in depth:" not in prompt
    _, proposal = _rows(run_dir, "history.jsonl")
    policy = proposal["metadata"]["prompt_diagnostics"]["prompt_context_policy"]
    assert policy["mutation_instruction_variant"] == "default"


def test_loop_preserves_a_prompt_programs_explicit_variant(tmp_path: Path) -> None:
    select = PromptDatabase.select

    def select_crossover(database: PromptDatabase) -> PromptProgram:
        program = select(database)
        program.context_policy["mutation_instruction_variant"] = "crossover"
        return program

    with patch.object(PromptDatabase, "select", select_crossover):
        prompts, _ = _evolve(
            tmp_path, "explicit", max_generations=1, proposals_per_generation=1,
            parent_selection_strategy="explore", adaptive_instruction_variant=True,
        )
    (prompt,) = prompts
    assert _EXPECTED_GUIDANCE["crossover", "diff"] in prompt
    assert "Explore breadth:" not in prompt


def test_prompt_module_reexports_policy_helpers():
    assert select_mutation_instruction_variant is (
        policy_module.select_mutation_instruction_variant
    )
    assert PromptInstructionVariantError is policy_module.PromptInstructionVariantError
