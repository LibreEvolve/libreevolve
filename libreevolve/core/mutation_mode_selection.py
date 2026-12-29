"""Per-proposal mutation-mode selection, including ``mutation_mode: adaptive``.

Run-wide edit modes, including ``ast_evolve_block_diff``, pass through. ``adaptive``
chooses per parent: an explicit ``adaptive_mutation_task_preference`` wins;
otherwise a short single-file workspace (within the configured char/file/
EVOLVE-block limits) gets a full rewrite and anything larger gets
search/replace diffs.  When the parent's recent failures with the chosen mode
reach ``adaptive_mutation_failure_switch_count``, the other mode is used.
LLM call failures do not count: they say nothing about the edit format.

The returned selection record is JSON-safe and is persisted with the
candidate and any failure record, so the choice can be replayed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from libreevolve.core.candidate import MUTATION_MODES, CandidateWorkspace, extract_evolve_blocks
from libreevolve.core.diff import AST_EVOLVE_BLOCK_DIFF

MUTATION_MODE_SELECTION_SCHEMA = "libreevolve.mutation_mode_selection.v1"
ADAPTIVE_MUTATION_POLICY_SCHEMA = "libreevolve.adaptive_mutation_mode_policy.v1"
_ADAPTIVE_EDIT_MODES = frozenset({"diff", "full"})
_NON_FORMAT_FAILURES = frozenset({"llm_mutation_failed"})


class AdaptiveMutationSettings(Protocol):
    mutation_mode: str
    adaptive_mutation_full_max_chars: int
    adaptive_mutation_full_max_files: int
    adaptive_mutation_full_max_evolve_blocks: int
    adaptive_mutation_task_preference: str
    adaptive_mutation_failure_switch_count: int


def failure_selected_mutation_mode(failure: Mapping[str, object]) -> object:
    """Return the edit mode a persisted failure record was generated with."""
    selection = failure.get("mutation_mode_selection")
    if isinstance(selection, Mapping) and selection.get("selected_mode") in MUTATION_MODES:
        return selection.get("selected_mode")
    return failure.get("mutation_mode")


def select_mutation_mode(
    settings: AdaptiveMutationSettings,
    workspace: CandidateWorkspace,
    parent_id: str,
    recent_failures: Sequence[Mapping[str, object]],
) -> tuple[str, dict]:
    """Return the effective edit mode and a replayable selection record."""
    configured = settings.mutation_mode
    if configured != "adaptive":
        if configured not in MUTATION_MODES:
            raise ValueError(f"unsupported mutation_mode {configured!r}")
        record = {
            "schema": MUTATION_MODE_SELECTION_SCHEMA,
            "configured_mode": configured,
            "selected_mode": configured,
            "effective_mode": configured,
            "selection_reason": "configured_run_wide_mode",
        }
        if configured == AST_EVOLVE_BLOCK_DIFF:
            record["operator_family"] = AST_EVOLVE_BLOCK_DIFF
        return configured, record

    text_char_count = sum(len(content) for content in workspace.files.values())
    evolve_block_count = sum(
        len(extract_evolve_blocks(content))
        for path, content in workspace.files.items()
        if path.endswith(".py")
    )
    candidate_shape = {
        "text_file_count": len(workspace.files),
        "text_char_count": text_char_count,
        "evolve_block_count": evolve_block_count,
        "static_file_count": len(workspace.static_files),
    }
    full_shape_eligible = (
        len(workspace.files) <= settings.adaptive_mutation_full_max_files
        and text_char_count <= settings.adaptive_mutation_full_max_chars
        and evolve_block_count <= settings.adaptive_mutation_full_max_evolve_blocks
    )
    preference = settings.adaptive_mutation_task_preference
    if preference in _ADAPTIVE_EDIT_MODES:
        selected, reason = preference, "explicit_task_preference"
    elif full_shape_eligible:
        selected, reason = "full", "short_single_workspace_full_rewrite"
    else:
        selected, reason = "diff", "large_or_multi_file_workspace_search_replace"

    parent_failures = [
        failure for failure in recent_failures
        if isinstance(failure, Mapping) and failure.get("parent_id") == parent_id
    ]
    initial = selected
    initial_failures = sum(
        1 for failure in parent_failures
        if failure_selected_mutation_mode(failure) == selected
        and failure.get("diff_error") not in _NON_FORMAT_FAILURES
        and failure.get("error") not in _NON_FORMAT_FAILURES
    )
    threshold = settings.adaptive_mutation_failure_switch_count
    switched = initial_failures >= threshold
    if switched:
        selected = "full" if selected == "diff" else "diff"
        reason = "parent_mode_failure_threshold_switch"
    return selected, {
        "schema": MUTATION_MODE_SELECTION_SCHEMA,
        "configured_mode": configured,
        "adaptive": True,
        "selected_mode": selected,
        "effective_mode": selected,
        "selection_reason": reason,
        "candidate_shape": candidate_shape,
        "full_shape_eligible": full_shape_eligible,
        "policy": {
            "schema": ADAPTIVE_MUTATION_POLICY_SCHEMA,
            "full_max_chars": settings.adaptive_mutation_full_max_chars,
            "full_max_files": settings.adaptive_mutation_full_max_files,
            "full_max_evolve_blocks": settings.adaptive_mutation_full_max_evolve_blocks,
            "task_preference": preference,
            "failure_switch_count": threshold,
        },
        "failure_history": {
            "parent_failure_count": len(parent_failures),
            "initial_mode": initial,
            "initial_mode_failure_count": initial_failures,
            "switch_threshold": threshold,
            "switched": switched,
        },
    }


__all__ = [
    "ADAPTIVE_MUTATION_POLICY_SCHEMA",
    "MUTATION_MODE_SELECTION_SCHEMA",
    "failure_selected_mutation_mode",
    "select_mutation_mode",
]
