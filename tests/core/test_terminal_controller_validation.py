import copy
import hashlib
import json

import pytest

from libreevolve.core.loop import validate_controller_state_snapshot


@pytest.fixture
def snapshot():
    return {
        "schema": "libreevolve.controller_state.v1",
        "status": "terminal_synchronous_controller_drained",
        "controller_model": "single_process_serial_loop",
        "resume_scope": "terminal_drained_state_only",
        "pending_work": {
            "queued_proposals": 0,
            "running_proposals": 0,
            "queued_evaluations": 0,
            "running_evaluations": 0,
            "in_flight_llm_calls": 0,
            "pending_archive_admissions": 0,
            "partially_completed_generation": False,
        },
        "terminal": {
            "stop_reason": "completed",
            "generations_completed": 3,
            "evaluations": 4,
        },
        "event_stream": {
            "status": "present",
            "event_count": 2,
            "replay_scope": "budget_counters_only",
        },
        "limitations": [
            "synchronous_terminal_snapshot_not_async_queue_checkpoint",
            "no_mid_generation_resume_boundary",
            "provider_outputs_not_replayed",
        ],
    }


def assert_result(snapshot, issues, status, pending_count):
    before = copy.deepcopy(snapshot)
    result = validate_controller_state_snapshot(snapshot)
    assert snapshot == before
    assert result == validate_controller_state_snapshot(copy.deepcopy(snapshot))
    assert result["issues"] == issues == result["record"]["issues"]
    assert result["status"] == result["record"]["status"] == status
    assert result["ok"] is (status == "verified")
    assert result["invalid_count"] == int(status == "invalid_record")
    assert result["overclaim_count"] == int(status == "overclaim")
    assert result["pending_work_count"] == pending_count
    assert result["record"]["pending_work_count"] == pending_count
    assert result["terminal_drained"] is (pending_count == 0)
    payload = json.dumps(result["record"], sort_keys=True, separators=(",", ":"))
    assert result["records_sha256"] == hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return result


def test_valid_serial_snapshot(snapshot):
    result = assert_result(snapshot, [], "verified", 0)
    assert result["record"] == {
        "status": "verified",
        "controller_model": "single_process_serial_loop",
        "resume_scope": "terminal_drained_state_only",
        "terminal_drained": True,
        "pending_work_count": 0,
        "event_stream_status": "present",
        "event_count": 2,
        "issues": [],
    }
    assert result["records_sha256"] == (
        "b4e8734759ab432e43099ae26102f8a738c378d77caf657cdf0d2813d9582ae5"  # pragma: allowlist secret
    )


@pytest.mark.parametrize("value", [[], {"unexpected": "status"}, None, "unsupported"])
@pytest.mark.parametrize("field", ["controller", "event_stream"])
@pytest.mark.parametrize("overclaim", [False, True])
def test_malformed_statuses(snapshot, value, field, overclaim):
    if field == "controller":
        snapshot["status"] = value
        issues = [
            "controller_model_status_mismatch",
            "controller_state_status_not_terminal_drained",
        ]
    else:
        snapshot["event_stream"]["status"] = value
        issues = ["invalid_event_stream_status"]
    if overclaim:
        snapshot["pending_work"]["queued_proposals"] = 2
        snapshot["resume_scope"] = "full_replay"
        issues += ["controller_pending_work_not_drained", "resume_scope_overclaimed"]
    result = assert_result(
        snapshot, sorted(issues), "overclaim" if overclaim else "invalid_record",
        2 if overclaim else 0,
    )
    assert result["record"]["event_stream_status"] == snapshot["event_stream"]["status"]


@pytest.mark.parametrize("value", ["present", "absent"])
def test_supported_event_stream_status(snapshot, value):
    snapshot["event_stream"]["status"] = value
    assert_result(snapshot, [], "verified", 0)
