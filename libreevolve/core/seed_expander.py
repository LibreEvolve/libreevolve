"""Bounded, offline seed expansion; integration and evaluation belong to callers.

Each proposal is an edit against a fresh copy of the original seed. The callback
returns None when its budget is exhausted; cancellation and callback failures
propagate. Expansion does not decide evaluator validity; the separate planning
helper assigns the resulting seeds to islands.
"""
from __future__ import annotations

from collections.abc import Callable, Collection
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal, Mapping

from libreevolve.core.candidate import (
    MUTATION_MODES,
    CandidateWorkspace,
    apply_workspace_mutation,
    workspace_tree_sha256,
)
from libreevolve.core.evaluation_operation import canonical_workspace_sha256
from libreevolve.core.database import (
    _MAX_CONTEXT_PROVENANCE_STRING_CHARS,
    validate_seed_source_record,
)
from libreevolve.core.jsonl import StrictJsonlError
from libreevolve.core.seed_policy import (
    SEED_INDEX_MODULO,
    SeedInitializationPlan,
    build_seed_initialization_plan,
)


@dataclass(frozen=True)
class Proposal:
    """A candidate mutation payload in one of the existing mutation modes."""

    text: object
    mode: str = "diff"


@dataclass(frozen=True)
class ExpandedSeed:
    workspace: CandidateWorkspace
    seed_idea_origin: str = "simple_baseline"
    seed_contribution_roles: list[str] = field(
        default_factory=lambda: ["automated_baseline_generator"]
    )


@dataclass(frozen=True)
class SeedExpansionResult:
    variants: tuple[ExpandedSeed, ...]
    seed_digest: str
    seed_allowed_reserved_paths: frozenset[str]
    attempts: int
    rejections: dict[str, int]
    stop_reason: Literal["batch_full", "attempt_limit", "budget_exhausted"]


def _fit_source_inventory(index: int, source: dict[str, object]) -> None:
    """Drop optional inventories only when the normalized record is too large."""
    def oversized() -> bool:
        try:
            validate_seed_source_record(index, source)
        except StrictJsonlError as exc:
            if str(exc) == (f"seed_sources[{index}] JSON exceeds "
                            f"{_MAX_CONTEXT_PROVENANCE_STRING_CHARS} chars"):
                return True
            # Other source validation remains the responsibility of the caller.
            return False
        return False

    for paths, count in (("files", "file_count"), ("static_files", "static_file_count")):
        if not oversized():
            return
        if paths in source:
            source.setdefault(count, len(source[paths]))
            del source[paths]
    if oversized() and "allowed_reserved_paths" in source:
        # Only the remaining primary file can require a reserved-path exception.
        primary = source.get("primary_file")
        source["allowed_reserved_paths"] = [
            path for path in source["allowed_reserved_paths"] if path == primary
        ]
    if oversized():
        raise StrictJsonlError(
            f"seed_sources[{index}] JSON exceeds {_MAX_CONTEXT_PROVENANCE_STRING_CHARS} chars"
        )


def _prepare_expanded_seed_initialization(
    original: CandidateWorkspace,
    source_metadata: Mapping[str, object],
    expansion: SeedExpansionResult,
    island_count: int,
    topology: str,
) -> tuple[list[CandidateWorkspace], list[dict[str, object]], SeedInitializationPlan]:
    """Align an unchanged original and accepted variants with a modulo island plan."""
    if canonical_workspace_sha256(original) != expansion.seed_digest:
        raise ValueError("original workspace does not match expansion result seed digest")

    if original.allowed_reserved_paths != expansion.seed_allowed_reserved_paths:
        raise ValueError("original workspace does not match expansion result allowed_reserved_paths")

    workspaces = [CandidateWorkspace.from_dict(original.to_dict())]
    workspaces.extend(
        CandidateWorkspace.from_dict(variant.workspace.to_dict())
        for variant in expansion.variants
    )
    original_source = deepcopy(dict(source_metadata))
    original_source["seed_index"] = 0
    sources = [original_source]
    for index, variant in enumerate(expansion.variants, start=1):
        variant_source = deepcopy(dict(source_metadata))
        workspace = variant.workspace
        variant_source["seed_index"] = index
        variant_source["primary_file"] = workspace.primary_file
        variant_source["files"] = sorted(workspace.files)
        variant_source["file_count"] = len(workspace.files)
        for key in (
            "seed_sha256", "seed_digest_status", "static_files",
            "static_file_count", "allowed_reserved_paths",
        ):
            variant_source.pop(key, None)
        if workspace.static_files:
            variant_source["static_files"] = sorted(
                item["path"] for item in workspace.static_files
            )
            variant_source["static_file_count"] = len(workspace.static_files)
        if workspace.allowed_reserved_paths:
            variant_source["allowed_reserved_paths"] = sorted(workspace.allowed_reserved_paths)
        variant_source["seed_idea_origin"] = variant.seed_idea_origin
        inherited_roles = variant_source.get("seed_contribution_roles", [])
        if isinstance(inherited_roles, list):
            roles = []
            for role in [*inherited_roles, *variant.seed_contribution_roles]:
                if role not in roles:
                    roles.append(role)
            variant_source["seed_contribution_roles"] = roles
        sources.append(variant_source)

    plan = build_seed_initialization_plan(
        seed_count=len(workspaces),
        n_islands=island_count,
        topology=topology,
        assignment=SEED_INDEX_MODULO,
    )
    for index, source in enumerate(sources):
        _fit_source_inventory(index, source)
    return workspaces, sources, plan


def _content_key(workspace: CandidateWorkspace) -> tuple[str, str]:
    """Compare the entry point and materialized files independently of provenance."""
    return workspace.primary_file, workspace_tree_sha256(workspace)


def expand_initial_seeds(
    seed: CandidateWorkspace,
    requested: int,
    attempt_limit: int,
    propose: Callable[[CandidateWorkspace, int], Proposal | None],
    *,
    editable_paths: Collection[str] | None = None,
) -> SeedExpansionResult:
    """Generate up to ``requested`` distinct edits, in callback order.

    Attempts are numbered from one and include a budget-exhaustion signal.
    Rejection counts have a fixed set of keys and sum to at most attempts.
    Editable path restrictions, when provided, use candidate mutation rules.
    """
    for name, value in (("requested", requested), ("attempt_limit", attempt_limit)):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")

    seed_record = seed.to_dict()
    original = CandidateWorkspace.from_dict(seed_record)
    seed_digest = canonical_workspace_sha256(original)
    seed_key = _content_key(original)
    seen: set[tuple[str, str]] = set()
    variants: list[ExpandedSeed] = []
    rejections = {"invalid": 0, "unchanged": 0, "duplicate": 0}
    attempts = 0
    stop_reason: Literal["batch_full", "attempt_limit", "budget_exhausted"] = "attempt_limit"
    while len(variants) < requested and attempts < attempt_limit:
        attempts += 1
        proposal = propose(CandidateWorkspace.from_dict(seed_record), attempts)
        if proposal is None:
            stop_reason = "budget_exhausted"
            break
        if (not isinstance(proposal, Proposal) or not isinstance(proposal.mode, str)
                or proposal.mode not in MUTATION_MODES):
            rejections["invalid"] += 1
            continue
        child, error = apply_workspace_mutation(
            original, proposal.text, proposal.mode, editable_paths=editable_paths
        )
        if error is not None:
            unchanged = error == "no_valid_changes" or error.endswith(":no_valid_changes")
            rejections["unchanged" if unchanged else "invalid"] += 1
            continue
        key = _content_key(child)
        if key == seed_key:
            rejections["unchanged"] += 1
        elif key in seen:
            rejections["duplicate"] += 1
        else:
            seen.add(key)
            variants.append(ExpandedSeed(child))
    if len(variants) == requested:
        stop_reason = "batch_full"
    return SeedExpansionResult(
        variants=tuple(variants),
        seed_digest=seed_digest,
        seed_allowed_reserved_paths=original.allowed_reserved_paths,
        attempts=attempts,
        rejections=rejections,
        stop_reason=stop_reason,
    )
