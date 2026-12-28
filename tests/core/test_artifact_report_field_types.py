"""Malformed JSON values must follow the artifact validation contracts."""

import pytest

from libreevolve.core.artifact_schema import (
    _runtime_restore_certification_issues,
    run_artifact_schema,
    validate_non_jsonl_artifact_policy_manifest,
    validate_run_artifact_bundle_report,
    validate_runtime_restore_certification_record,
)


def bundle_report():
    return {
        "schema": "libreevolve.run_artifact_bundle_report.v1",
        "accepted_stream_count": 0,
        "accepted_streams": [],
        "quarantine_stream_count": 0,
        "quarantine_streams": [],
        "quarantine_record_count": 0,
        "non_jsonl_checked_artifact_count": 4,
        "quarantine_validation_ok": True,
        "non_jsonl_validation_ok": True,
        "accepted_state_boundary": {
            "quarantine_rows_are_diagnostics": True,
            "quarantine_rows_replayed_as_state": False,
            "provider_output_replay": False,
            "pending_controller_work_replay": False,
        },
        "claim_ready": False,
        "claim_readiness": {"full_restore_replay_certification": False},
        "promotion_gate": {
            "schema": "libreevolve.run_artifact_bundle_promotion_gate.v1",
            "status": "passed",
            "validation_ok": True,
            "issue_codes": [],
            "accepted_state_only": True,
            "bundle_report_schema_validated": True,
            "provider_output_replay": False,
            "pending_controller_work_replay": False,
            "full_restore_replay_certification": False,
        },
    }


def certification():
    return {
        "schema": "libreevolve.full_resume_restore_certification.v1",
        "status": "compatible_surfaces_certified",
        "scope": "local_manifest_restore_inputs_only",
        "certified_surfaces": [
            "runtime_rng_state_snapshot", "runtime_llm_scheduler_state_snapshot",
            "runtime_archive_state_snapshot", "runtime_archive_programs_by_id",
            "runtime_budget_state_snapshot", "controller_budget_event_replay",
            "lineage_provider_boundary", "run_artifact_bundle_report",
        ],
        "run_artifact_bundle_report": {"status": "validated", "validation_ok": True},
        "accepted_quarantine_boundary": {
            "quarantine_rows_replayed_as_state": False,
            "quarantine_rows_are_diagnostics": True,
        },
        "compatible_resume_ready": True,
        "full_replay_ready": False,
        "provider_output_replay_ready": False,
        "pending_work_resume_ready": False,
        "resumed_trace_proof_ready": False,
    }


def manifest():
    schema = run_artifact_schema()
    pointers = {
        "manifest.json": {"path": "manifest.json", "present": True,
                          "hash_scope": "final_manifest_self_reference_deferred"},
        "best.py": {"path": "best.py", "present": True, "kind": "file",
                    "sha256": "a" * 64, "hash_scope": "file_bytes"},
        "best_workspace": {"path": "best_workspace", "present": True,
                           "kind": "directory", "tree_hash_status": "ok",
                           "tree_hash": "b" * 64,
                           "tree_hash_scope": "best_workspace_file_paths_and_sha256"},
        "evaluator_artifacts": {"path": "evaluator_artifacts", "present": True,
                                "kind": "directory", "tree_hash_status": "ok",
                                "tree_hash": "c" * 64,
                                "tree_hash_scope": "relative_file_paths_and_sha256"},
    }
    return {"artifact_schema": schema, "runtime": {"artifacts": pointers}}


def codes(result):
    assert result["ok"] is False
    return {issue["code"] for issue in result["issues"]}


def test_bundle_report_fixture_requires_quarantine_inventory():
    report = bundle_report()
    assert validate_run_artifact_bundle_report(report)["ok"] is True
    del report["quarantine_streams"]
    assert "invalid_quarantine_streams" in codes(validate_run_artifact_bundle_report(report))


@pytest.mark.parametrize("value", [[], {}])
def test_invalid_promotion_gate_status_aggregates(value):
    report = bundle_report()
    assert validate_run_artifact_bundle_report(report)["ok"] is True
    report["promotion_gate"]["status"] = value
    report["claim_ready"] = True
    assert {"invalid_promotion_gate_status", "claim_ready_overclaim"} <= codes(
        validate_run_artifact_bundle_report(report)
    )


@pytest.mark.parametrize("value", [[], {}])
def test_invalid_certification_status_aggregates(value):
    record = certification()
    assert validate_runtime_restore_certification_record(record) == record
    record["run_artifact_bundle_report"]["status"] = value
    record["compatible_resume_ready"] = False
    assert {"invalid_restore_certification_bundle_report_status",
            "restore_certification_compatible_resume_not_ready"} <= {
        issue["code"] for issue in _runtime_restore_certification_issues(record)
    }
    with pytest.raises(ValueError, match="invalid_restore_certification_bundle_report_status"):
        validate_runtime_restore_certification_record(record)


@pytest.mark.parametrize("value", [[], {}])
@pytest.mark.parametrize("name,field,code", [
    ("best.py", "hash_scope", "invalid_non_jsonl_file_hash_scope"),
    ("best_workspace", "tree_hash_scope", "invalid_non_jsonl_tree_hash_scope"),
    ("evaluator_artifacts", "tree_hash_scope", "invalid_non_jsonl_tree_hash_scope"),
])
def test_invalid_pointer_scope_aggregates(value, name, field, code):
    data = manifest()
    assert validate_non_jsonl_artifact_policy_manifest(data)["ok"] is True
    data["runtime"]["artifacts"][name][field] = value
    data["runtime"]["artifacts"][name]["path"] = "wrong"
    assert {code, "non_jsonl_runtime_path_mismatch"} <= codes(
        validate_non_jsonl_artifact_policy_manifest(data)
    )


def test_supported_scopes_and_certification_statuses():
    data = manifest()
    del data["runtime"]["artifacts"]["best.py"]["hash_scope"]
    assert validate_non_jsonl_artifact_policy_manifest(data)["ok"] is True
    record = certification()
    record["run_artifact_bundle_report"] = {"status": "absent", "validation_ok": None}
    assert validate_runtime_restore_certification_record(record) == record
