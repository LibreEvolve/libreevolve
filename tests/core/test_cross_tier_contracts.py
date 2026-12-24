"""Frozen cross-tier schema contracts (see docs/adr/alphaevolve_data_contracts.md).

Each versioned record format that crosses a tier boundary (candidate,
evaluator, archive, event streams) is fingerprinted from the runtime code
that produces or validates it, using fictional fixtures only. The fingerprint
records field names and JSON value types, never values. ``FROZEN_CONTRACTS``
holds the accepted fingerprint for every version identifier.

A change to a fingerprint under an unchanged version identifier is breaking
drift and fails. A new version identifier must be added to
``FROZEN_CONTRACTS``; a superseded one stays there marked ``retired``.

Everything here is offline: no model requests and no evaluator subprocesses.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import re
from collections.abc import Callable, Mapping

import pytest

import libreevolve.core.budget_contract as budget_contract
import libreevolve.core.candidate_toolchain as candidate_toolchain
import libreevolve.core.database as database
import libreevolve.core.loop as loop
import libreevolve.population.program as program_module
from libreevolve.core import artifact_schema
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import (
    EVALUATE_CONTRACT_REASONS,
    EVALUATE_IO_CONTRACT,
    EvaluationResult,
    EvaluationStageResult,
)
from libreevolve.population.program import ObjectiveScoreVector, Program
from libreevolve.problems.loader import (
    SEED_VALIDATION_POLICIES,
    SEED_VALIDATION_REPORT_SCHEMA,
    STRICT_SEED_POLICY,
    SeedPin,
    SeedValidation,
    SeedValidationCode,
    SeedValidationReport,
)

INTERFACES = ("candidate", "evaluator", "archive", "events")

_FICTIONAL_CODE = "def solve():\n    return 1\n"
_FICTIONAL_METRICS_SCHEMA = (
    {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]},
    {"name": "cost", "direction": "minimize", "bounds": [0.0, 10.0]},
)


# --------------------------------------------------------------------------
# Fingerprinting
# --------------------------------------------------------------------------


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    raise TypeError(f"record value is not JSON shaped: {type(value).__name__}")


def record_fields(record: Mapping[str, object]) -> dict[str, str]:
    """Return ``{field: json_type}`` for one record, sorted by field."""

    return {str(key): _json_type(record[key]) for key in sorted(record)}


def sorted_names(values) -> list[str]:
    return sorted(str(value) for value in values)


def canonical_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Fictional runtime records
# --------------------------------------------------------------------------


def _fictional_program(**overrides: object) -> Program:
    values: dict[str, object] = {
        "id": "fictional-candidate-0001",
        "code": _FICTIONAL_CODE,
        "fitness": 0.5,
        "generation": 1,
        "parent_id": "fictional-parent-0001",
        "lineage": ["fictional-parent-0001"],
        "metrics": {"score": 0.5, "cost": 2.0},
        "evaluation": {"is_valid": True, "error": None, "metadata": {}},
    }
    values.update(overrides)
    return Program(**values)  # type: ignore[arg-type]


def _fictional_evaluation_result() -> EvaluationResult:
    stage = EvaluationStageResult(name="stage_1", passed=True, score=0.5)
    return EvaluationResult(
        fitness=0.5,
        metrics={"score": 0.5, "cost": 2.0},
        is_valid=True,
        stages=[stage],
    )


def _fictional_objective_record() -> dict:
    vector = ObjectiveScoreVector.from_metrics(
        {"score": 0.5, "cost": 2.0}, list(_FICTIONAL_METRICS_SCHEMA)
    )
    return vector.to_record()


def _fictional_seed_report() -> dict:
    workspace = CandidateWorkspace({"main.py": _FICTIONAL_CODE}, "main.py")
    pin = SeedPin.from_workspace(0, workspace)
    validation = SeedValidation(0, SeedValidationCode.VALID, pin.sha256, pin.sha256)
    return SeedValidationReport(STRICT_SEED_POLICY, (pin,), (validation,)).to_record()


def _fictional_admission_event() -> dict:
    event = {
        "archive_sequence": 1,
        "island_id": 0,
        "admitted": True,
        "reason": "admitted",
        "cell": [0, 1],
        "threshold": 0.0,
        "evaluation_is_valid": True,
        "cell_admitted": True,
        "elite_retained": True,
        "sampling_eligible": True,
        "search_state_changed": True,
        "previous_occupant_id": None,
    }
    record = database._archive_admission_event_record(
        _fictional_program(), event, admission_sequence=1
    )
    return artifact_schema.versioned_record(
        artifact_schema.ARCHIVE_EVENT_RECORD_SCHEMA, record
    )


# --------------------------------------------------------------------------
# Current contracts, derived from runtime code
# --------------------------------------------------------------------------


def _candidate_contracts() -> dict[str, dict]:
    objective = _fictional_objective_record()
    return {
        artifact_schema.HISTORY_RECORD_SCHEMA: {
            "interface": "candidate",
            "fingerprint": {
                "program_dataclass_fields": [f.name for f in dataclasses.fields(Program)],
                "record": record_fields(
                    database._program_history_record(_fictional_program())
                ),
            },
        },
        program_module.OBJECTIVE_SCORE_VECTOR_POLICY: {
            "interface": "candidate",
            "fingerprint": {
                "record": record_fields(objective),
                "objective_entry": record_fields(objective["objectives"][0]),
                "directions": list(program_module.OBJECTIVE_SCORE_DIRECTIONS),
            },
        },
        candidate_toolchain.CANDIDATE_BUILD_INPUTS_SCHEMA: {
            "interface": "candidate",
            "fingerprint": {
                "top_level_fields": sorted_names(candidate_toolchain._TOP_LEVEL_KEYS),
                "toolchain_fields": sorted_names(candidate_toolchain._TOOLCHAIN_KEYS),
                "toolchain_lock_fields": {
                    schema: sorted_names(keys)
                    for schema, keys in sorted(candidate_toolchain._LOCK_KEYS.items())
                },
                "version_output_normalization": (
                    candidate_toolchain.VERSION_OUTPUT_NORMALIZATION
                ),
            },
        },
        SEED_VALIDATION_REPORT_SCHEMA: {
            "interface": "candidate",
            "fingerprint": {
                "record": record_fields(_fictional_seed_report()),
                "pin": record_fields(_fictional_seed_report()["pins"][0]),
                "seed": record_fields(_fictional_seed_report()["seeds"][0]),
                "codes": sorted(code.value for code in SeedValidationCode),
                "policies": sorted_names(SEED_VALIDATION_POLICIES),
            },
        },
    }


def _evaluator_contracts() -> dict[str, dict]:
    result = _fictional_evaluation_result().to_dict()
    evaluated = _fictional_program(
        evaluation=_fictional_evaluation_result().to_dict()
    )
    return {
        EVALUATE_IO_CONTRACT: {
            "interface": "evaluator",
            "fingerprint": {
                "contract_reasons": sorted_names(EVALUATE_CONTRACT_REASONS),
                "evaluation_result": record_fields(result),
                "evaluation_stage_result": record_fields(result["stages"][0]),
                "accounting_fields": sorted_names(result["accounting"]),
                "accounting_schema": result["accounting"]["schema"],
            },
        },
        artifact_schema.EVALUATOR_RESULT_RECORD_SCHEMA: {
            "interface": "evaluator",
            "fingerprint": {
                "record": record_fields(
                    artifact_schema.versioned_record(
                        artifact_schema.EVALUATOR_RESULT_RECORD_SCHEMA,
                        loop._evaluator_result_record(evaluated, 0),
                    )
                ),
            },
        },
    }


def _archive_contracts() -> dict[str, dict]:
    schema = artifact_schema.run_artifact_schema()
    return {
        artifact_schema.ARCHIVE_EVENT_RECORD_SCHEMA: {
            "interface": "archive",
            "fingerprint": {
                "admission_record": record_fields(_fictional_admission_event()),
            },
        },
        artifact_schema.RUN_MANIFEST_SCHEMA: {
            "interface": "archive",
            "fingerprint": {
                "artifact_schema_version": schema["version"],
                "legacy_record_policy": schema["legacy_record_policy"],
                "top_level_fields": sorted_names(schema),
                "run_artifact_names": sorted_names(artifact_schema.RUN_ARTIFACT_NAMES),
                "non_jsonl_artifact_fields": {
                    name: sorted_names(entry)
                    for name, entry in sorted(schema["non_jsonl_artifacts"].items())
                },
                "artifact_schema_sha256": canonical_sha256(schema),
            },
        },
    }


def _event_contracts() -> dict[str, dict]:
    schema = artifact_schema.run_artifact_schema()
    envelope = artifact_schema.versioned_record("fictional.record.v1", {})
    return {
        "libreevolve.versioned_record_envelope": {
            "interface": "events",
            "fingerprint": {
                "envelope": record_fields(envelope),
                "schema_version": envelope["schema_version"],
                "jsonl_record_families": schema["jsonl_records"],
                "quarantine_record_families": {
                    name: entry["source_record_schema"]
                    for name, entry in sorted(schema["quarantine_jsonl_records"].items())
                },
                "quarantine_diagnostic_schema": artifact_schema.QUARANTINE_RECORD_SCHEMA,
            },
        },
        budget_contract.CONTROLLER_BUDGET_EVENT_SCHEMA: {
            "interface": "events",
            "fingerprint": {
                "kinds": sorted_names(budget_contract.CONTROLLER_BUDGET_EVENT_KINDS),
                "state_schema": budget_contract.CONTROLLER_BUDGET_STATE_SCHEMA,
                "limit_fields": dict(sorted(budget_contract._BUDGET_LIMIT_FIELDS.items())),
                "consumed_int_fields": sorted_names(
                    budget_contract._BUDGET_CONSUMED_INT_FIELDS
                ),
                "consumed_number_fields": sorted_names(
                    budget_contract._BUDGET_CONSUMED_NUMBER_FIELDS
                ),
                "consumed_role_map_fields": sorted_names(
                    budget_contract._BUDGET_CONSUMED_MAP_FIELDS
                    | budget_contract._BUDGET_CONSUMED_NUMBER_MAP_FIELDS
                ),
            },
        },
    }


def current_contracts() -> dict[str, dict]:
    contracts: dict[str, dict] = {}
    for builder in (
        _candidate_contracts,
        _evaluator_contracts,
        _archive_contracts,
        _event_contracts,
    ):
        for version, entry in builder().items():
            if version in contracts:
                raise AssertionError(f"duplicate contract version {version!r}")
            contracts[version] = entry
    return contracts


# --------------------------------------------------------------------------
# Drift policy
# --------------------------------------------------------------------------


def contract_drift(
    frozen: Mapping[str, Mapping], current: Mapping[str, Mapping]
) -> list[str]:
    """Return one issue per contract that drifted from its frozen fingerprint."""

    issues: list[str] = []
    for version in sorted(current):
        entry = current[version]
        accepted = frozen.get(version)
        if accepted is None:
            issues.append(f"unfrozen_version: {version} has no frozen fingerprint")
            continue
        if accepted.get("retired"):
            issues.append(f"retired_version_reused: {version} was retired")
            continue
        if accepted.get("interface") != entry.get("interface"):
            issues.append(
                f"interface_changed: {version} moved from "
                f"{accepted.get('interface')!r} to {entry.get('interface')!r}"
            )
        if accepted.get("fingerprint") != entry.get("fingerprint"):
            changed = _changed_parts(accepted.get("fingerprint"), entry.get("fingerprint"))
            issues.append(
                f"unversioned_breaking_drift: {version} changed {changed} "
                "without a new version identifier"
            )
    for version in sorted(set(frozen) - set(current)):
        if not frozen[version].get("retired"):
            issues.append(
                f"frozen_version_missing: {version} is no longer produced; "
                "mark it retired instead of deleting it"
            )
    return issues


def _changed_parts(accepted: object, current: object) -> list[str]:
    if not isinstance(accepted, Mapping) or not isinstance(current, Mapping):
        return ["<fingerprint>"]
    return sorted(
        key
        for key in set(accepted) | set(current)
        if accepted.get(key) != current.get(key)
    )


# --------------------------------------------------------------------------
# Frozen fingerprints. Append new versions; never edit an existing entry.
# --------------------------------------------------------------------------

FROZEN_CONTRACTS: dict[str, dict] = {
    "libreevolve.history.program.v1": {
        "interface": "candidate",
        "fingerprint": {
            "program_dataclass_fields": [
                "id",
                "code",
                "fitness",
                "generation",
                "parent_id",
                "lineage",
                "metadata",
                "metrics",
                "evaluation",
                "files",
                "primary_file",
                "allowed_reserved_paths",
                "static_files"
            ],
            "record": {
                "code": "str",
                "evaluation": "object",
                "files": "object",
                "fitness": "float",
                "generation": "int",
                "id": "str",
                "lineage": "array",
                "metadata": "object",
                "metrics": "object",
                "parent_id": "str",
                "primary_file": "str",
                "record_schema": "str",
                "schema_version": "int",
                "workspace_path_policy": "object"
            }
        }
    },
    "finite_raw_objective_vector_v1": {
        "interface": "candidate",
        "fingerprint": {
            "record": {
                "metric_order": "array",
                "objectives": "array",
                "policy": "str"
            },
            "objective_entry": {
                "bounds": "array",
                "clamped": "bool",
                "direction": "str",
                "name": "str",
                "normalized": "float",
                "value": "float"
            },
            "directions": [
                "maximize",
                "minimize"
            ]
        }
    },
    "libreevolve.candidate_build_inputs.v1": {
        "interface": "candidate",
        "fingerprint": {
            "top_level_fields": [
                "dependency_lock_sha256",
                "language",
                "schema",
                "toolchain",
                "toolchain_lock"
            ],
            "toolchain_fields": [
                "candidates",
                "executable_sha256",
                "version_command",
                "version_output_sha256"
            ],
            "toolchain_lock_fields": {
                "libreevolve.c_toolchain_lock.v1": [
                    "external_dependencies",
                    "language_standard",
                    "optimization",
                    "output",
                    "source"
                ],
                "libreevolve.oci_image_lock.v1": [
                    "image",
                    "image_version",
                    "manifest_checked_at",
                    "manifest_source"
                ]
            },
            "version_output_normalization": "decoded_text_newlines_lf_then_strict_json_v1"
        }
    },
    "libreevolve.seed_validation_report.v1": {
        "interface": "candidate",
        "fingerprint": {
            "record": {
                "all_valid": "bool",
                "blocks_evolution": "bool",
                "failure_codes": "array",
                "pins": "array",
                "policy": "str",
                "schema": "str",
                "seed_count": "int",
                "seeds": "array"
            },
            "pin": {
                "seed_index": "int",
                "workspace_sha256": "str"
            },
            "seed": {
                "code": "str",
                "missing_metrics": "array",
                "observed_workspace_sha256": "str",
                "ok": "bool",
                "pinned_workspace_sha256": "str",
                "seed_index": "int"
            },
            "codes": [
                "seed_below_valid_threshold",
                "seed_evaluator_error",
                "seed_evaluator_invalid",
                "seed_malformed_metrics",
                "seed_missing_declared_metrics",
                "seed_non_finite_fitness",
                "seed_not_evaluated",
                "seed_valid",
                "seed_workspace_mutated"
            ],
            "policies": [
                "alphaevolve_strict",
                "permissive_baseline"
            ]
        }
    },
    "libreevolve.evaluate_io.v1": {
        "interface": "evaluator",
        "fingerprint": {
            "contract_reasons": [
                "descriptor_out_of_bounds",
                "empty_objectives",
                "evaluate_import_error",
                "evaluate_raised",
                "invalid_descriptor_type",
                "invalid_descriptors",
                "invalid_eval_inputs",
                "invalid_is_valid",
                "invalid_metric_bounds",
                "invalid_metric_direction",
                "invalid_metric_type",
                "malformed_outputs",
                "missing_declared_descriptors",
                "missing_declared_metrics",
                "missing_evaluate",
                "non_mapping_result",
                "non_string_keys",
                "nonfinite_descriptor",
                "nonfinite_metric",
                "not_json_serializable",
                "undeclared_descriptors",
                "undeclared_metrics",
                "unsupported_evaluate_signature"
            ],
            "evaluation_result": {
                "accounting": "object",
                "elapsed_sec": "float",
                "error": "null",
                "fitness": "float",
                "is_valid": "bool",
                "metadata": "object",
                "metrics": "object",
                "stages": "array",
                "stderr": "str",
                "stdout": "str"
            },
            "evaluation_stage_result": {
                "elapsed_sec": "float",
                "error": "null",
                "metadata": "object",
                "metrics": "object",
                "name": "str",
                "passed": "bool",
                "score": "float",
                "stderr": "str",
                "stdout": "str"
            },
            "accounting_fields": [
                "configured_stage_samples",
                "retry_attempts",
                "sample_budget_exhaustions",
                "schema",
                "stage_budget_exhaustions",
                "subprocess_attempts",
                "timeout_count"
            ],
            "accounting_schema": "evaluator_accounting_v1"
        }
    },
    "libreevolve.evaluator_result.v1": {
        "interface": "evaluator",
        "fingerprint": {
            "record": {
                "candidate_id": "str",
                "candidate_type": "null",
                "configured_stage_count": "int",
                "evaluator_mode": "null",
                "execution_output": "object",
                "generation": "int",
                "is_valid": "bool",
                "llm_feedback_count": "int",
                "metric_names": "array",
                "metrics": "object",
                "parent_id": "str",
                "record_schema": "str",
                "row_id": "str",
                "row_index": "int",
                "schema_version": "int",
                "score": "float",
                "source_policy": "str",
                "stage_summary_io": "object"
            }
        }
    },
    "libreevolve.archive_event.v1": {
        "interface": "archive",
        "fingerprint": {
            "admission_record": {
                "admission_sequence": "int",
                "admitted": "bool",
                "archive_sequence": "int",
                "canonical_program_id": "str",
                "cell": "array",
                "cell_admitted": "bool",
                "elite_retained": "bool",
                "evaluation_is_valid": "bool",
                "event_type": "str",
                "island_id": "int",
                "previous_occupant_id": "null",
                "program_id": "str",
                "reason": "str",
                "record_schema": "str",
                "sampling_eligible": "bool",
                "schema_version": "int",
                "search_state_changed": "bool",
                "selection_score": "float",
                "threshold": "float"
            }
        }
    },
    "libreevolve.run_manifest.v1": {
        "interface": "archive",
        "fingerprint": {
            "artifact_schema_version": 1,
            "legacy_record_policy": "missing_schema_version_accepted_as_legacy_v0",
            "top_level_fields": [
                "generated_artifact_inventory",
                "jsonl_records",
                "legacy_record_policy",
                "name",
                "non_jsonl_artifacts",
                "quarantine_jsonl_records",
                "version"
            ],
            "run_artifact_names": [
                "archive_events.jsonl",
                "archive_events_invalid.jsonl",
                "best.py",
                "best_workspace",
                "controller_budget_events.jsonl",
                "controller_budget_events_invalid.jsonl",
                "evaluator_artifacts",
                "evaluator_results.jsonl",
                "failure_history.jsonl",
                "failure_history_invalid.jsonl",
                "history.jsonl",
                "history_invalid.jsonl",
                "llm_calls.jsonl",
                "llm_calls_invalid.jsonl",
                "manifest.json",
                "manifest_invalid.jsonl",
                "prompt_history.jsonl",
                "prompt_history_invalid.jsonl"
            ],
            "non_jsonl_artifact_fields": {
                "best.py": [
                    "hash_policy",
                    "kind",
                    "lifecycle_status",
                    "path",
                    "presence",
                    "reader_owner",
                    "runtime_pointer_location",
                    "writer_owner"
                ],
                "best_workspace": [
                    "hash_policy",
                    "kind",
                    "lifecycle_status",
                    "path",
                    "presence",
                    "reader_owner",
                    "runtime_pointer_location",
                    "writer_owner"
                ],
                "evaluator_artifacts": [
                    "hash_policy",
                    "kind",
                    "lifecycle_status",
                    "path",
                    "presence",
                    "reader_owner",
                    "runtime_pointer_location",
                    "writer_owner"
                ],
                "manifest.json": [
                    "hash_policy",
                    "kind",
                    "lifecycle_status",
                    "path",
                    "presence",
                    "reader_owner",
                    "runtime_pointer_location",
                    "writer_owner"
                ]
            },
            "artifact_schema_sha256": "5deb52fb76d55158905579e59b829947d2097f4713a993b447b11b007201424f"  # pragma: allowlist secret
        }
    },
    "libreevolve.versioned_record_envelope": {
        "interface": "events",
        "fingerprint": {
            "envelope": {
                "record_schema": "str",
                "schema_version": "int"
            },
            "schema_version": 1,
            "jsonl_record_families": {
                "history.jsonl": "libreevolve.history.program.v1",
                "evaluator_results.jsonl": "libreevolve.evaluator_result.v1",
                "failure_history.jsonl": "libreevolve.failure_history.v1",
                "archive_events.jsonl": "libreevolve.archive_event.v1",
                "llm_calls.jsonl": {
                    "call": "libreevolve.llm_call.v1",
                    "reward": "libreevolve.llm_reward.v1"
                },
                "prompt_history.jsonl": "libreevolve.prompt_history.v1",
                "controller_budget_events.jsonl": "libreevolve.controller_budget_event.v1"
            },
            "quarantine_record_families": {
                "archive_events_invalid.jsonl": "libreevolve.archive_event.v1",
                "controller_budget_events_invalid.jsonl": "libreevolve.controller_budget_event.v1",
                "failure_history_invalid.jsonl": "libreevolve.failure_history.v1",
                "history_invalid.jsonl": "libreevolve.history.program.v1",
                "llm_calls_invalid.jsonl": {
                    "call": "libreevolve.llm_call.v1",
                    "reward": "libreevolve.llm_reward.v1"
                },
                "manifest_invalid.jsonl": "libreevolve.run_manifest.v1",
                "prompt_history_invalid.jsonl": "libreevolve.prompt_history.v1"
            },
            "quarantine_diagnostic_schema": "libreevolve.strict_jsonl_quarantine_diagnostic.v1"
        }
    },
    "libreevolve.controller_budget_event.v1": {
        "interface": "events",
        "fingerprint": {
            "kinds": [
                "candidate_evaluation",
                "candidate_evaluation_cache_hit",
                "generation_completed",
                "generation_started",
                "llm_call",
                "seed_evaluation",
                "stop"
            ],
            "state_schema": "libreevolve.controller_budget_state.v1",
            "limit_fields": {
                "llm_role_cost_microusd_limits": "int_mapping",
                "llm_role_provider_attempt_limits": "int_mapping",
                "llm_role_seconds_limits": "number_mapping",
                "llm_role_token_limits": "int_mapping",
                "max_evaluations": "optional_int",
                "max_evaluator_retry_attempts": "optional_int",
                "max_evaluator_sample_budget_exhaustions": "optional_int",
                "max_evaluator_seconds": "optional_number",
                "max_evaluator_stage_budget_exhaustions": "optional_int",
                "max_evaluator_stage_samples": "optional_int",
                "max_evaluator_subprocess_attempts": "optional_int",
                "max_evaluator_timeouts": "optional_int",
                "max_generations": "int",
                "max_llm_calls": "optional_int",
                "max_llm_cost_microusd": "optional_int",
                "max_llm_provider_attempts": "optional_int",
                "max_llm_seconds": "optional_number",
                "max_llm_tokens": "optional_int",
                "max_runtime_seconds": "optional_number"
            },
            "consumed_int_fields": [
                "candidate_evaluations",
                "evaluations",
                "evaluator_retry_attempts",
                "evaluator_sample_budget_exhaustions",
                "evaluator_stage_budget_exhaustions",
                "evaluator_stage_samples",
                "evaluator_subprocess_attempts",
                "evaluator_timeouts",
                "generations_completed",
                "generations_started",
                "llm_calls",
                "llm_cost_microusd",
                "llm_provider_attempts",
                "llm_tokens",
                "seed_evaluations"
            ],
            "consumed_number_fields": [
                "evaluator_seconds",
                "llm_seconds",
                "runtime_seconds"
            ],
            "consumed_role_map_fields": [
                "llm_cost_microusd_by_role",
                "llm_provider_attempts_by_role",
                "llm_seconds_by_role",
                "llm_tokens_by_role"
            ]
        }
    }
}


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


def test_every_core_interface_has_frozen_contracts() -> None:
    covered = {entry["interface"] for entry in FROZEN_CONTRACTS.values()}
    assert covered == set(INTERFACES)
    for entry in FROZEN_CONTRACTS.values():
        assert entry["interface"] in INTERFACES
        assert isinstance(entry["fingerprint"], dict) and entry["fingerprint"]


@pytest.mark.parametrize("interface", INTERFACES)
def test_runtime_matches_frozen_contracts(interface: str) -> None:
    current = {
        version: entry
        for version, entry in current_contracts().items()
        if entry["interface"] == interface
    }
    frozen = {
        version: entry
        for version, entry in FROZEN_CONTRACTS.items()
        if entry["interface"] == interface
    }
    assert current, f"no runtime contracts derived for {interface}"
    assert contract_drift(frozen, current) == []


def test_current_contracts_are_deterministic_and_json_serializable() -> None:
    first = current_contracts()
    second = current_contracts()
    assert first == second
    assert json.loads(json.dumps(first, sort_keys=True)) == first


def test_frozen_version_identifiers_carry_a_version_suffix() -> None:
    for version in FROZEN_CONTRACTS:
        if version == "libreevolve.versioned_record_envelope":
            continue
        assert re.fullmatch(r"[a-z0-9_.]+[._]v[0-9]+", version), version


def test_schema_version_constants_are_frozen() -> None:
    assert artifact_schema.ARTIFACT_SCHEMA_VERSION == 1
    assert artifact_schema.LEGACY_RECORD_POLICY == (
        "missing_schema_version_accepted_as_legacy_v0"
    )


def _mutate(path: tuple[str, ...], action: Callable[[dict, str], None]):
    def apply(contracts: dict[str, dict]) -> dict[str, dict]:
        mutated = copy.deepcopy(contracts)
        target = mutated
        for key in path[:-1]:
            target = target[key]
        action(target, path[-1])
        return mutated

    return apply


_BREAKING_MUTATIONS = {
    "candidate_field_removed": _mutate(
        (artifact_schema.HISTORY_RECORD_SCHEMA, "fingerprint", "record", "lineage"),
        lambda target, key: target.pop(key),
    ),
    "candidate_field_added": _mutate(
        (program_module.OBJECTIVE_SCORE_VECTOR_POLICY, "fingerprint", "record", "weights"),
        lambda target, key: target.__setitem__(key, "array"),
    ),
    "evaluator_field_retyped": _mutate(
        (EVALUATE_IO_CONTRACT, "fingerprint", "evaluation_result", "is_valid"),
        lambda target, key: target.__setitem__(key, "str"),
    ),
    "evaluator_reason_removed": _mutate(
        (EVALUATE_IO_CONTRACT, "fingerprint", "contract_reasons"),
        lambda target, key: target.__setitem__(key, target[key][1:]),
    ),
    "archive_field_renamed": _mutate(
        (
            artifact_schema.ARCHIVE_EVENT_RECORD_SCHEMA,
            "fingerprint",
            "admission_record",
        ),
        lambda target, key: target.__setitem__(
            key,
            {
                ("retained" if name == "elite_retained" else name): kind
                for name, kind in target[key].items()
            },
        ),
    ),
    "archive_manifest_digest_changed": _mutate(
        (
            artifact_schema.RUN_MANIFEST_SCHEMA,
            "fingerprint",
            "artifact_schema_sha256",
        ),
        lambda target, key: target.__setitem__(key, "0" * 64),
    ),
    "event_stream_schema_swapped": _mutate(
        (
            "libreevolve.versioned_record_envelope",
            "fingerprint",
            "jsonl_record_families",
            "archive_events.jsonl",
        ),
        lambda target, key: target.__setitem__(key, "libreevolve.archive_event.v2"),
    ),
    "event_kind_added": _mutate(
        (budget_contract.CONTROLLER_BUDGET_EVENT_SCHEMA, "fingerprint", "kinds"),
        lambda target, key: target[key].append("fictional_kind"),
    ),
}


@pytest.mark.parametrize("name", sorted(_BREAKING_MUTATIONS))
def test_unversioned_breaking_drift_is_rejected(name: str) -> None:
    drifted = _BREAKING_MUTATIONS[name](FROZEN_CONTRACTS)
    issues = contract_drift(FROZEN_CONTRACTS, drifted)
    assert len(issues) == 1
    assert issues[0].startswith("unversioned_breaking_drift:")


def test_drift_rejected_for_every_interface() -> None:
    interfaces = {
        current_contracts()[version]["interface"]
        for version in (
            artifact_schema.HISTORY_RECORD_SCHEMA,
            EVALUATE_IO_CONTRACT,
            artifact_schema.ARCHIVE_EVENT_RECORD_SCHEMA,
            budget_contract.CONTROLLER_BUDGET_EVENT_SCHEMA,
        )
    }
    assert interfaces == set(INTERFACES)


def test_new_version_must_be_frozen_and_old_version_retired() -> None:
    current = copy.deepcopy(FROZEN_CONTRACTS)
    old = artifact_schema.ARCHIVE_EVENT_RECORD_SCHEMA
    new = "libreevolve.archive_event.v2"
    bumped = copy.deepcopy(current)
    entry = bumped.pop(old)
    entry["fingerprint"]["admission_record"]["fictional_field"] = "str"
    bumped[new] = entry

    issues = contract_drift(FROZEN_CONTRACTS, bumped)
    assert sorted(issue.split(":")[0] for issue in issues) == [
        "frozen_version_missing",
        "unfrozen_version",
    ]

    frozen = copy.deepcopy(FROZEN_CONTRACTS)
    frozen[old]["retired"] = True
    frozen[new] = copy.deepcopy(entry)
    assert contract_drift(frozen, bumped) == []


def test_retired_version_cannot_be_reused() -> None:
    frozen = copy.deepcopy(FROZEN_CONTRACTS)
    frozen[EVALUATE_IO_CONTRACT]["retired"] = True
    issues = contract_drift(frozen, copy.deepcopy(FROZEN_CONTRACTS))
    assert issues == [f"retired_version_reused: {EVALUATE_IO_CONTRACT} was retired"]


def test_interface_reassignment_is_rejected() -> None:
    current = copy.deepcopy(FROZEN_CONTRACTS)
    current[EVALUATE_IO_CONTRACT]["interface"] = "candidate"
    issues = contract_drift(FROZEN_CONTRACTS, current)
    assert issues and issues[0].startswith("interface_changed:")


def test_fingerprints_carry_no_values() -> None:
    history = current_contracts()[artifact_schema.HISTORY_RECORD_SCHEMA]
    text = json.dumps(history)
    assert "fictional-candidate-0001" not in text
    assert _FICTIONAL_CODE not in text
