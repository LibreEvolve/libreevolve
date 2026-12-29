"""Validate a pre-implementation ThetaEvolve-style model-update declaration.

A model-update adapter would train a model on evaluator-scored rollouts, as
described in ThetaEvolve v1 (arXiv:2511.23473v1, sections 3.3-4.1). This module
only checks that a proposed adapter is *declared* with versioned inputs, pinned
task and evaluator identities, bounded resources, fail-closed failure handling
and an independent review record. It performs no training, downloads no model,
contacts no provider and evaluates no candidate. A valid receipt is never
evidence that an adapter exists, that a run happened, or that any reported
result was reproduced.

Version 1 declarations must leave every execution authorization ``false``; this
issue authorizes no training or live evaluation. Use
``python -m libreevolve.model_update_contract DECLARATION.json [BASELINE.json]``
to print a deterministic receipt, optionally with an identity comparison against
a baseline declaration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "libreevolve.model_update_contract.v1"
RECEIPT_SCHEMA = "libreevolve.model_update_receipt.v1"
ROLLOUT_SCHEMA = "libreevolve.model_update_rollouts.v1"
SOURCE_PAPER_ID = "2511.23473"
SOURCE_VERSIONS = ("v1",)

TOP_LEVEL_FIELDS = frozenset(
    {
        "schema",
        "adapter_id",
        "source",
        "task",
        "evaluator",
        "base_model",
        "rollouts",
        "reward",
        "optimizer",
        "resources",
        "failure_handling",
        "review",
        "authorization",
    }
)
SOURCE_FIELDS = frozenset({"paper_id", "version", "pdf_sha256", "upstream_repository", "upstream_commit"})
TASK_FIELDS = frozenset({"task_id", "version", "sha256"})
EVALUATOR_FIELDS = frozenset({"evaluator_id", "version", "sha256", "direction", "tolerance"})
BASE_MODEL_FIELDS = frozenset({"model_id", "revision", "sha256"})
ROLLOUT_FIELDS = frozenset({"schema", "parents_per_batch", "responses_per_parent", "max_response_tokens", "temperature", "seed"})
REWARD_FIELDS = frozenset({"mode", "preserve_negative_penalties", "clip_min", "clip_max"})
OPTIMIZER_FIELDS = frozenset({"algorithm", "clip_low", "clip_high", "learning_rate"})
RESOURCE_FIELDS = frozenset(
    {
        "max_update_steps",
        "max_wall_seconds",
        "max_accelerator_hours",
        "max_concurrent_verifiers",
        "max_checkpoint_bytes",
        "network",
        "held_out_cases_in_rollouts",
    }
)
REVIEW_FIELDS = frozenset({"status", "author", "reviewer", "reviewed_commit"})
AUTHORIZATION_FIELDS = frozenset({"training", "live_evaluation", "model_download", "reference"})

DIRECTIONS = ("maximize", "minimize")
REWARD_MODES = ("raw_score", "normalized_clipped")
OPTIMIZERS = ("grpo",)
NETWORK_POLICIES = ("none", "model_download_only")
REVIEW_STATUSES = ("pending", "approved", "changes_requested")
FAILURE_KINDS = (
    "evaluator_error",
    "evaluator_timeout",
    "missing_metric",
    "nonfinite_reward",
    "checkpoint_write_failure",
    "resource_limit",
    "cancellation",
)
FAILURE_ACTIONS = ("abort", "quarantine_sample")
#: Failures that leave the trained state or the budget untrustworthy must stop the run.
MUST_ABORT = frozenset({"checkpoint_write_failure", "resource_limit", "cancellation"})
#: Identity fields two declarations must share before their rollouts are compared.
IDENTITY_FIELDS = (
    ("source", "paper_id"),
    ("source", "version"),
    ("source", "pdf_sha256"),
    ("task", "task_id"),
    ("task", "version"),
    ("task", "sha256"),
    ("evaluator", "evaluator_id"),
    ("evaluator", "version"),
    ("evaluator", "sha256"),
    ("evaluator", "direction"),
    ("evaluator", "tolerance"),
)
#: Gates no offline declaration can close.
OPEN_GATES = ("adapter_not_implemented", "no_authorized_live_evidence")

_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_MUTABLE_REVISIONS = frozenset({"main", "master", "head", "latest", "default", "dev", "nightly"})


class ModelUpdateContractError(ValueError):
    """A declaration violates the model-update contract.

    ``reason`` is a stable machine-readable code; ``path`` names the field.
    """

    def __init__(self, reason: str, path: str, detail: str) -> None:
        super().__init__(f"{path}: {reason}: {detail}")
        self.reason = reason
        self.path = path


@dataclass(frozen=True)
class IdentityComparison:
    matched: bool
    mismatched_fields: tuple[str, ...]


def _unique_object(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ModelUpdateContractError("duplicate_key", key, "JSON object repeats a key")
        result[key] = value
    return result


def _reject_constant(token: str) -> None:
    raise ModelUpdateContractError("nonfinite_number", "$", f"{token} is not allowed")


def _section(data: Mapping[str, Any], name: str, fields: frozenset[str]) -> Mapping[str, Any]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise ModelUpdateContractError("invalid_type", name, "expected an object")
    if set(value) != fields:
        missing = sorted(fields - set(value))
        extra = sorted(set(value) - fields)
        raise ModelUpdateContractError("invalid_fields", name, f"missing={missing} unexpected={extra}")
    return value


def _text(section: Mapping[str, Any], path: str, key: str) -> str:
    value = section[key]
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ModelUpdateContractError("invalid_text", f"{path}.{key}", "expected nonempty trimmed text")
    return value


def _choice(section: Mapping[str, Any], path: str, key: str, choices: Sequence[str]) -> str:
    value = section[key]
    if value not in choices:
        raise ModelUpdateContractError("invalid_choice", f"{path}.{key}", f"expected one of {list(choices)}")
    return value


def _digest(section: Mapping[str, Any], path: str, key: str) -> str:
    value = section[key]
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ModelUpdateContractError("invalid_digest", f"{path}.{key}", "expected lowercase hex SHA-256")
    return value


def _flag(section: Mapping[str, Any], path: str, key: str) -> bool:
    value = section[key]
    if not isinstance(value, bool):
        raise ModelUpdateContractError("invalid_type", f"{path}.{key}", "expected a boolean")
    return value


def _integer(section: Mapping[str, Any], path: str, key: str, minimum: int = 1) -> int:
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ModelUpdateContractError("invalid_bound", f"{path}.{key}", f"expected an integer >= {minimum}")
    return value


def _number(section: Mapping[str, Any], path: str, key: str, *, positive: bool = False) -> float:
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ModelUpdateContractError("invalid_type", f"{path}.{key}", "expected a finite number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ModelUpdateContractError("nonfinite_number", f"{path}.{key}", "expected a finite number") from exc
    if not math.isfinite(number):
        raise ModelUpdateContractError("nonfinite_number", f"{path}.{key}", "expected a finite number")
    if value < 0 or (positive and value == 0):
        raise ModelUpdateContractError("invalid_bound", f"{path}.{key}", "expected a positive number" if positive else "expected a nonnegative number")
    return number


def validate(data: Any) -> dict[str, Any]:
    """Validate a decoded declaration and return its normalized summary.

    Raises :class:`ModelUpdateContractError` on the first violation.
    """
    if not isinstance(data, dict):
        raise ModelUpdateContractError("invalid_type", "$", "expected an object")
    if set(data) != TOP_LEVEL_FIELDS:
        missing = sorted(TOP_LEVEL_FIELDS - set(data))
        extra = sorted(set(data) - TOP_LEVEL_FIELDS)
        raise ModelUpdateContractError("invalid_fields", "$", f"missing={missing} unexpected={extra}")
    if data["schema"] != SCHEMA:
        raise ModelUpdateContractError("unsupported_schema", "schema", f"expected {SCHEMA}")
    adapter_id = _text(data, "$", "adapter_id")

    source = _section(data, "source", SOURCE_FIELDS)
    if source["paper_id"] != SOURCE_PAPER_ID:
        raise ModelUpdateContractError("invalid_choice", "source.paper_id", f"expected {SOURCE_PAPER_ID}")
    _choice(source, "source", "version", SOURCE_VERSIONS)
    _digest(source, "source", "pdf_sha256")
    repository = _text(source, "source", "upstream_repository")
    if not repository.startswith("https://"):
        raise ModelUpdateContractError("invalid_text", "source.upstream_repository", "expected an https URL")
    commit = source["upstream_commit"]
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ModelUpdateContractError("unpinned_revision", "source.upstream_commit", "expected a full 40-character commit")

    task = _section(data, "task", TASK_FIELDS)
    for key in ("task_id", "version"):
        _text(task, "task", key)
    _digest(task, "task", "sha256")

    evaluator = _section(data, "evaluator", EVALUATOR_FIELDS)
    for key in ("evaluator_id", "version"):
        _text(evaluator, "evaluator", key)
    _digest(evaluator, "evaluator", "sha256")
    _choice(evaluator, "evaluator", "direction", DIRECTIONS)
    _number(evaluator, "evaluator", "tolerance")

    model = _section(data, "base_model", BASE_MODEL_FIELDS)
    _text(model, "base_model", "model_id")
    revision = _text(model, "base_model", "revision")
    if revision.lower() in _MUTABLE_REVISIONS:
        raise ModelUpdateContractError("unpinned_revision", "base_model.revision", "a mutable branch name is not a pinned revision")
    _digest(model, "base_model", "sha256")

    rollouts = _section(data, "rollouts", ROLLOUT_FIELDS)
    if rollouts["schema"] != ROLLOUT_SCHEMA:
        raise ModelUpdateContractError("unsupported_schema", "rollouts.schema", f"expected {ROLLOUT_SCHEMA}")
    parents = _integer(rollouts, "rollouts", "parents_per_batch")
    responses = _integer(rollouts, "rollouts", "responses_per_parent")
    _integer(rollouts, "rollouts", "max_response_tokens")
    _number(rollouts, "rollouts", "temperature")
    _integer(rollouts, "rollouts", "seed", minimum=0)

    reward = _section(data, "reward", REWARD_FIELDS)
    _choice(reward, "reward", "mode", REWARD_MODES)
    if _flag(reward, "reward", "preserve_negative_penalties") is not True:
        raise ModelUpdateContractError("penalty_not_preserved", "reward.preserve_negative_penalties", "invalid-candidate penalties must stay distinguishable from scores")
    clip_min = _number(reward, "reward", "clip_min")
    clip_max = _number(reward, "reward", "clip_max", positive=True)
    if not clip_min < clip_max:
        raise ModelUpdateContractError("invalid_bound", "reward.clip_max", "expected clip_min < clip_max")

    optimizer = _section(data, "optimizer", OPTIMIZER_FIELDS)
    _choice(optimizer, "optimizer", "algorithm", OPTIMIZERS)
    clip_low = _number(optimizer, "optimizer", "clip_low", positive=True)
    clip_high = _number(optimizer, "optimizer", "clip_high", positive=True)
    if clip_low > clip_high:
        raise ModelUpdateContractError("invalid_bound", "optimizer.clip_high", "expected clip_low <= clip_high")
    _number(optimizer, "optimizer", "learning_rate", positive=True)

    resources = _section(data, "resources", RESOURCE_FIELDS)
    for key in ("max_update_steps", "max_wall_seconds", "max_concurrent_verifiers", "max_checkpoint_bytes"):
        _integer(resources, "resources", key)
    _number(resources, "resources", "max_accelerator_hours", positive=True)
    _choice(resources, "resources", "network", NETWORK_POLICIES)
    if _flag(resources, "resources", "held_out_cases_in_rollouts"):
        raise ModelUpdateContractError("held_out_exposed", "resources.held_out_cases_in_rollouts", "held-out cases must stay out of rollouts and rewards")

    failures = data["failure_handling"]
    if not isinstance(failures, dict):
        raise ModelUpdateContractError("invalid_type", "failure_handling", "expected an object")
    if set(failures) != set(FAILURE_KINDS):
        missing = sorted(set(FAILURE_KINDS) - set(failures))
        extra = sorted(set(failures) - set(FAILURE_KINDS))
        raise ModelUpdateContractError("invalid_fields", "failure_handling", f"missing={missing} unexpected={extra}")
    for kind in FAILURE_KINDS:
        action = _choice(failures, "failure_handling", kind, FAILURE_ACTIONS)
        if kind in MUST_ABORT and action != "abort":
            raise ModelUpdateContractError("unsafe_failure_action", f"failure_handling.{kind}", "this failure must abort the update")

    review = _section(data, "review", REVIEW_FIELDS)
    status = _choice(review, "review", "status", REVIEW_STATUSES)
    author = _text(review, "review", "author")
    reviewer = review["reviewer"]
    reviewed_commit = review["reviewed_commit"]
    if status == "pending":
        if reviewer is not None or reviewed_commit is not None:
            raise ModelUpdateContractError("invalid_review", "review", "a pending review names no reviewer or commit")
    else:
        reviewer = _text(review, "review", "reviewer")
        if reviewer.casefold() == author.casefold():
            raise ModelUpdateContractError("review_not_independent", "review.reviewer", "the reviewer must differ from the author")
        if not isinstance(reviewed_commit, str) or not _COMMIT.fullmatch(reviewed_commit):
            raise ModelUpdateContractError("unpinned_revision", "review.reviewed_commit", "expected a full 40-character commit")

    authorization = _section(data, "authorization", AUTHORIZATION_FIELDS)
    for key in ("training", "live_evaluation", "model_download"):
        if _flag(authorization, "authorization", key):
            raise ModelUpdateContractError("execution_not_authorized", f"authorization.{key}", f"{SCHEMA} declarations authorize no execution")
    if authorization["reference"] is not None:
        raise ModelUpdateContractError("execution_not_authorized", "authorization.reference", "expected null in a pre-implementation declaration")

    gates = list(OPEN_GATES)
    if status != "approved":
        gates.insert(1, "independent_review_not_approved")
    return {
        "adapter_id": adapter_id,
        "candidates_per_batch": parents * responses,
        "review_status": status,
        "identity": {f"{a}.{b}": data[a][b] for a, b in IDENTITY_FIELDS},
        "open_gates": gates,
    }


def compare_identity(declaration: Mapping[str, Any], baseline: Mapping[str, Any]) -> IdentityComparison:
    """Report which source, task and evaluator identity fields differ.

    Both inputs must already pass :func:`validate`. A match only says the two
    declarations name the same identities; it does not check the files behind them.
    """
    mismatched = tuple(f"{a}.{b}" for a, b in IDENTITY_FIELDS if declaration[a][b] != baseline[a][b])
    return IdentityComparison(not mismatched, mismatched)


def load(raw: bytes) -> Any:
    """Decode strict UTF-8 JSON: duplicate keys and NaN/Infinity are rejected."""
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)


def receipt(raw: bytes, baseline_raw: bytes | None = None) -> dict[str, Any]:
    """Return a deterministic receipt for a declaration and optional baseline."""
    data = load(raw)
    summary = validate(data)
    result: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "contract": SCHEMA,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "canonical_sha256": hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
        "status": "declared_not_executed",
        "execution_permitted": False,
        **summary,
    }
    if baseline_raw is not None:
        baseline = load(baseline_raw)
        validate(baseline)
        comparison = compare_identity(data, baseline)
        result["baseline"] = {
            "input_sha256": hashlib.sha256(baseline_raw).hexdigest(),
            "identity_matched": comparison.matched,
            "mismatched_fields": list(comparison.mismatched_fields),
        }
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("declaration", help="UTF-8 JSON model-update declaration")
    parser.add_argument("baseline", nargs="?", help="optional baseline declaration for identity comparison")
    args = parser.parse_args(argv)
    try:
        baseline = Path(args.baseline).read_bytes() if args.baseline else None
        result = receipt(Path(args.declaration).read_bytes(), baseline)
    except ModelUpdateContractError as exc:
        print(f"invalid model-update declaration: {exc} [reason={exc.reason}]", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"invalid model-update declaration: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
