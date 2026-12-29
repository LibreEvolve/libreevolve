"""Bind an exported best artifact to the validator boundary that admitted it (#658).

Both export paths call :func:`compute_validator_boundary_binding`:
:func:`libreevolve.core.best_artifacts.export_best_artifacts` (the run's own
``best.py``/``best_workspace`` export) and
:func:`libreevolve.export_verification.export_best_artifact` (the verified
export). :func:`libreevolve.export_verification.verify_export` recomputes the
binding from the exported run records alone. All three use the same checks,
so a program API caller cannot export or certify a best program that the run's
validator boundary did not admit.

The checks read only ``manifest.json`` and ``history.jsonl``. They refuse,
with one reason from :data:`VALIDATOR_BOUNDARY_BINDING_REASONS`:

* a run whose persisted validator-boundary evidence is inconsistent
  (:func:`~libreevolve.core.validator_policy.validate_run_artifact_validator_boundary_consistency`);
* a best program missing from ``history.jsonl``, or whose history row differs
  from the program being exported;
* a best program that is invalid, has a non-finite fitness or is below the
  pre-admission threshold;
* a best program the archive saw as invalid or did not admit (diagnostic or
  history-only retention);
* a best program whose evaluation carries no validator boundary;
* a best program whose evaluation stages did not all run and pass;
* a best program scored by a validator file the run manifest does not pin.

On success the binding is a new versioned record
(:data:`EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA`). It records which
validator execution policy, which evaluator source bundle, which validator
file and which evaluation result the export is bound to. It is an optional
field on export records. No frozen cross-tier format changes.

Honesty boundary: the binding says the persisted run records agree with each
other. It does not prove the records were not forged as a whole, and local
subprocess validators are not a security sandbox.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Iterable, Mapping

from libreevolve.core.validator_policy import (
    validate_run_artifact_validator_boundary_consistency,
)

EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA = (
    "libreevolve.export_validator_boundary_binding.v1"
)
#: Field name used on export records that carry the binding.
VALIDATOR_BOUNDARY_BINDING_FIELD = "validator_boundary_binding"

#: Mirrors ``libreevolve.core.loop.VALID_THRESHOLD``, the pre-admission gate.
VALID_THRESHOLD = 0.0

#: Stages that run before any validator; a best program needs a later stage.
PRE_VALIDATOR_STAGES = frozenset({"diff", "syntax", "mutation_consistency"})

#: Reasons a best artifact is refused at the validator boundary.
VALIDATOR_BOUNDARY_BINDING_REASONS = (
    "validator_boundary_inconsistent",
    "best_not_in_history",
    "best_result_mismatch",
    "best_invalid",
    "best_diagnostic_retained",
    "best_validator_boundary_missing",
    "best_stage_not_run",
    "validator_hash_mismatch",
    "validator_boundary_binding_mismatch",
)


class ValidatorBoundaryBindingError(ValueError):
    """The best artifact is not bound to the run's validator boundary."""

    def __init__(self, reason: str, message: str) -> None:
        if reason not in VALIDATOR_BOUNDARY_BINDING_REASONS:
            raise ValueError(f"unknown validator boundary binding reason: {reason!r}")
        super().__init__(f"[{reason}] {message}")
        self.reason = reason
        self.detail = message


def canonical_sha256(value: object) -> str:
    """SHA-256 of ``value`` as canonical JSON (sorted keys, no whitespace)."""
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def compute_validator_boundary_binding(
    run_dir: str | Path,
    manifest: Mapping[str, object],
    history: Iterable[Mapping[str, object]],
    best_program_id: str,
    *,
    expected_files: Mapping[str, str] | None = None,
    expected_primary_file: str | None = None,
) -> dict:
    """Check the best program against the run's validator boundary.

    ``run_dir`` holds the ``manifest.json`` and ``history.jsonl`` that
    ``manifest`` and ``history`` were read from; the run-wide boundary check
    reads them again from there. ``expected_files`` and
    ``expected_primary_file``, when given, must equal the best program's
    history row. Returns the binding record or raises
    :class:`ValidatorBoundaryBindingError`.
    """
    validation = validate_run_artifact_validator_boundary_consistency(
        run_dir,
        require_manifest_policy=True,
        require_history=True,
        require_evaluation_attempt=True,
    )
    if not validation.ok:
        codes = sorted({issue.code for issue in validation.issues})
        raise ValidatorBoundaryBindingError(
            "validator_boundary_inconsistent",
            "run validator-boundary evidence is inconsistent: " + ", ".join(codes[:5]),
        )
    policies = manifest.get("policies")
    policy = policies.get("validator_execution") if isinstance(policies, Mapping) else None
    if not isinstance(policy, Mapping):  # pragma: no cover - the check above refuses it
        raise ValidatorBoundaryBindingError(
            "validator_boundary_inconsistent", "manifest has no validator execution policy"
        )

    row = _best_row(history, best_program_id)
    if expected_files is not None or expected_primary_file is not None:
        if (expected_files is not None and row.get("files") != dict(expected_files)) or (
            expected_primary_file is not None
            and row.get("primary_file") != expected_primary_file
        ):
            raise ValidatorBoundaryBindingError(
                "best_result_mismatch",
                f"history row for {best_program_id!r} differs from the exported program",
            )

    evaluation = row.get("evaluation")
    if not isinstance(evaluation, Mapping):
        raise ValidatorBoundaryBindingError(
            "best_validator_boundary_missing",
            f"best program {best_program_id!r} has no evaluation record",
        )
    _require_valid(row, evaluation, best_program_id)
    _require_admitted(row, best_program_id)
    metadata = evaluation.get("metadata")
    boundary = metadata.get("validator_boundary") if isinstance(metadata, Mapping) else None
    if not isinstance(boundary, Mapping):
        raise ValidatorBoundaryBindingError(
            "best_validator_boundary_missing",
            f"best program {best_program_id!r} never crossed the validator boundary",
        )
    stage_names = _require_stages(evaluation, metadata, best_program_id)
    sources = _evaluator_sources(manifest)
    validator_sha256 = _best_validator_sha256(metadata, sources, best_program_id)

    return {
        "schema": EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA,
        "validator_boundary_verified": True,
        "best_program_id": best_program_id,
        "validator_execution_policy_sha256": canonical_sha256(policy),
        "validator_boundary_sha256": canonical_sha256(boundary),
        "evaluator_bundle_sha256": canonical_sha256(sources),
        "validator": validator_sha256,
        "result": {
            "is_valid": True,
            "stages": stage_names,
            "evaluation_sha256": canonical_sha256(_evaluation_verdict(evaluation)),
        },
    }


def require_matching_binding(recorded: object, computed: Mapping[str, object]) -> None:
    """Raise unless ``recorded`` equals the freshly ``computed`` binding."""
    if recorded != dict(computed):
        raise ValidatorBoundaryBindingError(
            "validator_boundary_binding_mismatch",
            "recorded validator boundary binding differs from the run records",
        )


def problem_validator_sha256(problem_dir: str | Path, validator: object) -> str | None:
    """SHA-256 of the bound validator file in ``problem_dir``, if it names one.

    Returns ``None`` when the binding names no problem-relative validator
    (embedded evaluators, redacted paths). Raises
    :class:`ValidatorBoundaryBindingError` when the file is missing or its
    bytes differ from the run's.
    """
    if not isinstance(validator, Mapping):
        return None
    relative = validator.get("relative_path")
    expected = validator.get("sha256")
    if not isinstance(relative, str) or not relative or not isinstance(expected, str):
        return None
    root = Path(problem_dir).resolve()
    path = (root / Path(*relative.split("/"))).resolve()
    try:
        path.relative_to(root)
        actual = _sha256_file(path)
    except (OSError, ValueError) as exc:
        raise ValidatorBoundaryBindingError(
            "validator_hash_mismatch", f"bound validator {relative!r} is unreadable: {exc}"
        ) from exc
    if actual != expected:
        raise ValidatorBoundaryBindingError(
            "validator_hash_mismatch",
            f"validator {relative!r} changed since the run",
        )
    return actual


# --------------------------------------------------------------------------


def _best_row(history: Iterable[Mapping[str, object]], best_program_id: str) -> Mapping:
    matches = [row for row in history if row.get("id") == best_program_id]
    if not matches:
        raise ValidatorBoundaryBindingError(
            "best_not_in_history", f"best program {best_program_id!r} is not in history.jsonl"
        )
    if len(matches) > 1:
        raise ValidatorBoundaryBindingError(
            "best_not_in_history",
            f"best program {best_program_id!r} appears {len(matches)} times in history.jsonl",
        )
    return matches[0]


def _require_valid(row: Mapping, evaluation: Mapping, program_id: str) -> None:
    if evaluation.get("is_valid") is not True or (
        "is_valid" in row and row.get("is_valid") is not True
    ):
        raise ValidatorBoundaryBindingError(
            "best_invalid", f"best program {program_id!r} was not valid"
        )
    fitness = row.get("fitness")
    try:
        finite_fitness = (
            not isinstance(fitness, bool)
            and isinstance(fitness, (int, float))
            and math.isfinite(float(fitness))
            and float(fitness) >= VALID_THRESHOLD
        )
    except (OverflowError, ValueError):
        finite_fitness = False
    if not finite_fitness:
        raise ValidatorBoundaryBindingError(
            "best_invalid",
            f"best program {program_id!r} has no finite fitness at or above {VALID_THRESHOLD}",
        )


def _require_admitted(row: Mapping, program_id: str) -> None:
    metadata = row.get("metadata")
    admission = metadata.get("archive_admission") if isinstance(metadata, Mapping) else None
    if admission is None:
        return  # seeds record admission in archive_events.jsonl only
    if not isinstance(admission, Mapping) or (
        ("evaluation_is_valid" in admission and admission.get("evaluation_is_valid") is not True)
        or admission.get("admitted") is not True
    ):
        raise ValidatorBoundaryBindingError(
            "best_diagnostic_retained",
            f"best program {program_id!r} was not admitted to the archive as valid",
        )


def _require_stages(evaluation: Mapping, metadata: Mapping, program_id: str) -> list[str]:
    stages = evaluation.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValidatorBoundaryBindingError(
            "best_stage_not_run", f"best program {program_id!r} records no evaluation stages"
        )
    names: list[str] = []
    for stage in stages:
        if not isinstance(stage, Mapping) or not isinstance(stage.get("name"), str):
            raise ValidatorBoundaryBindingError(
                "best_stage_not_run", f"best program {program_id!r} has a malformed stage"
            )
        if stage.get("passed") is not True:
            raise ValidatorBoundaryBindingError(
                "best_stage_not_run",
                f"stage {stage['name']!r} of best program {program_id!r} did not pass",
            )
        names.append(stage["name"])
    if all(name in PRE_VALIDATOR_STAGES for name in names):
        raise ValidatorBoundaryBindingError(
            "best_stage_not_run", f"no validator stage ran for best program {program_id!r}"
        )
    cascade = metadata.get("cascade_exit")
    if isinstance(cascade, Mapping):
        planned = cascade.get("configured_stages_planned")
        ran = cascade.get("configured_stages_run")
        counts_supplied = "configured_stages_planned" in cascade or "configured_stages_run" in cascade
        counts_valid = (
            isinstance(planned, int)
            and not isinstance(planned, bool)
            and planned >= 0
            and isinstance(ran, int)
            and not isinstance(ran, bool)
            and ran >= 0
            and ran <= planned
        )
        if cascade.get("category") != "passed" or (
            counts_supplied and (not counts_valid or ran != planned)
        ):
            raise ValidatorBoundaryBindingError(
                "best_stage_not_run",
                f"configured stages of best program {program_id!r} did not all run",
            )
    return names


#: Deterministic verdict fields of an evaluation and of each stage. Measured
#: durations, captured output and diagnostics metadata vary between identical
#: seeded runs, so they stay out of ``result.evaluation_sha256``.
_VERDICT_FIELDS = ("is_valid", "error", "fitness", "metrics")
_STAGE_VERDICT_FIELDS = ("name", "passed", "score", "error", "metrics")


def _evaluation_verdict(evaluation: Mapping) -> dict:
    stages = evaluation.get("stages")
    return {
        **{key: evaluation.get(key) for key in _VERDICT_FIELDS},
        "stages": [
            {key: stage.get(key) for key in _STAGE_VERDICT_FIELDS}
            for stage in (stages if isinstance(stages, list) else [])
            if isinstance(stage, Mapping)
        ],
    }


def _evaluator_sources(manifest: Mapping) -> list:
    problem = manifest.get("problem")
    sources = problem.get("evaluator_sources") if isinstance(problem, Mapping) else None
    return list(sources) if isinstance(sources, list) else []


def _best_validator_sha256(
    metadata: Mapping, sources: list, program_id: str
) -> dict | None:
    path_hash = metadata.get("validate_path_hash")
    if path_hash is None:
        return None  # embedded evaluator or candidate runner: bundle hash only
    for source in sources:
        if isinstance(source, Mapping) and source.get("path_hash") == path_hash:
            sha = source.get("sha256")
            if source.get("status") != "ok" or not isinstance(sha, str):
                break
            relative = source.get("relative_path")
            return {
                "role": source.get("role"),
                "relative_path": relative if isinstance(relative, str) else None,
                "sha256": sha,
            }
    raise ValidatorBoundaryBindingError(
        "validator_hash_mismatch",
        f"best program {program_id!r} was scored by a validator the run manifest does not pin",
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
