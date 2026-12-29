"""Private, offline inspection of an unevaluated generation-zero seed prompt.

Section measurements describe the packed template before the final whole-prompt
cap; they do not attribute characters remaining after middle truncation.
"""
from __future__ import annotations

import random
from collections.abc import Callable

from libreevolve.core.config import Config
from libreevolve.core.mutation_mode_selection import select_mutation_mode
from libreevolve.core.prompt import PromptSampler, validate_prompt_section_budget_report
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def inspect_assembled_prompt(
    problem: Problem,
    config: Config,
    *,
    token_counter: Callable[[str], int] | None = None,
    token_counter_name: str = "local",
) -> dict:
    """Summarize a first seed prompt without evaluation or provider creation.

    No prompt body, seed text, context or guard findings are returned. The
    selected seed is unevaluated and there are no inspirations or plugins.
    A supplied counter must be local; the helper never discovers a backend.
    The final token fit is None when no token limit is configured.
    """
    if problem.initial_workspaces:
        workspace = problem.initial_workspaces[0]
        parent = Program(id="seed", files=dict(workspace.files),
                         primary_file=workspace.primary_file,
                         allowed_reserved_paths=workspace.allowed_reserved_paths,
                         static_files=workspace.static_files)
    elif problem.initial_programs:
        parent = Program(id="seed", code=problem.initial_programs[0])
    else:
        raise ValueError("a seed program is required for prompt inspection")
    guard = HoldoutLeakGuard.from_partition(problem.held_out, config.prompt_holdout_labels)
    sampler = PromptSampler(
        config.prompt_variants, random.Random(config.seed),
        max_prompt_chars=config.prompt_max_chars,
        max_prompt_estimated_tokens=config.prompt_max_estimated_tokens,
        explicit_context_roles=config.explicit_context_roles,
        explicit_context_role_max_chars=config.explicit_context_role_max_chars,
        explicit_context_role_max_estimated_tokens=config.explicit_context_role_max_estimated_tokens,
        artifact_content_mode=config.prompt_artifact_content_mode,
        artifact_content_max_bytes=config.prompt_artifact_content_max_bytes,
        artifact_content_max_chars=config.prompt_artifact_content_max_chars,
        prompt_format_options=config.prompt_format_options,
        prompt_variant_semantic_policy=config.prompt_variant_semantic_policy,
        prompt_token_counter=token_counter, prompt_token_counter_name=token_counter_name,
        holdout_guard=guard if guard.active else None,
        context_mode="semantic_delta" if config.prompt_context_mode == "semantic_delta" else "full_code",
        semantic_delta_limit=config.semantic_delta_max_entries,
    )
    mode, _ = select_mutation_mode(config, parent.workspace(), parent.id, [])
    prompt = sampler.build(
        parent, [], problem, "", mutation_mode=mode,
        capture_proposal_metadata=config.capture_proposal_metadata,
    )
    metadata = sampler.last_metadata
    report = metadata["section_budget"]
    if not validate_prompt_section_budget_report(report)["ok"]:
        raise ValueError("invalid prompt section budget report")
    sections = {
        section["name"]: {key: section.get(key) for key in (
            "chars", "occurrences", "rendered_estimate_chars", "estimated_tokens", "provider_tokens"
        )}
        for section in report["sections"]
    }
    packing = report["packing"]
    decisions = [
        {key: decision[key] for key in (
            "name", "action", "original_chars", "replacement_chars", "rendered_chars_after"
        )}
        for decision in packing["decisions"]
    ]
    estimated_tokens = metadata["estimated_tokens"]
    provider_tokens = metadata.get("provider_tokens")
    final_token_count = estimated_tokens if provider_tokens is None else provider_tokens
    token_limit = sampler.max_prompt_estimated_tokens
    return {
        "sections": sections,
        "token_count_policy": report["token_count_policy"],
        "provider_token_counter": report.get("provider_token_counter"),
        "max_estimated_tokens": token_limit,
        "template_literal_chars_before_cap": report["template_overhead_chars"],
        "section_chars_before_cap": report["required_section_chars"] + report["optional_section_chars"],
        "prompt_chars_before_cap": report["rendered_chars_before_cap"],
        "estimated_tokens_before_cap": report["estimated_tokens_before_cap"],
        "provider_tokens_before_cap": report.get("provider_tokens_before_cap"),
        "prompt_chars": len(prompt),
        "estimated_tokens": estimated_tokens,
        "provider_tokens": provider_tokens,
        "final_tokens_fit": None if token_limit is None else final_token_count <= token_limit,
        "packing": {"status": report["packing_status"], "decisions": decisions},
        "final_truncated": metadata["truncated"],
        "holdout_guard": "passed" if guard.active else "not_active",
    }
