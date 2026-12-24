import copy
import hashlib
import json
import math

import pytest

from libreevolve.core.compute_budget_config import (
    ComputeBudgetConfigError,
    compute_budget_config_sha256,
    normalize_compute_budget_config,
)


def _normalize(value, *, run_id):
    return normalize_compute_budget_config(value, run_id=run_id)


def test_absent_compute_budget_preserves_legacy_shape_and_has_explicit_hash():
    normalized = _normalize(None, run_id="run-absent")

    assert normalized is None
    assert compute_budget_config_sha256(normalized) == hashlib.sha256(b"null").hexdigest()


def test_enabled_compute_budget_is_fully_normalized_and_run_scoped():
    normalized = _normalize({"enabled": True}, run_id="run-alpha")

    assert normalized == {
        "enabled": True,
        "budget_id": "run-alpha",
        "reservation_compute_hours": 0.001,
        "reservation_lease_seconds": 3600.0,
        "resources": {"cpu_cores": 1.0, "memory_gib": 0.0, "gpu_count": 0.0},
        "limits": {
            "max_candidate_compute_hours": None,
            "max_compute_hours": None,
            "max_cost_microusd": None,
            "max_cpu_cores": None,
            "max_gpu_count": None,
            "max_memory_gib": None,
            "max_provider_attempts": None,
            "max_tokens": None,
            "max_worker_leases": 1,
        },
        "checkpoint_policy": {
            "every_operation": True,
            "retention": "latest_and_event_stream",
        },
    }
    assert normalized["budget_id"] != "default"


def test_run_scoped_default_identity_changes_with_run_id():
    first = _normalize({"enabled": True}, run_id="run-one")
    second = _normalize({"enabled": True}, run_id="run-two")

    assert first["budget_id"] == "run-one"
    assert second["budget_id"] == "run-two"
    assert compute_budget_config_sha256(first) != compute_budget_config_sha256(second)


def test_explicit_compute_budget_values_are_normalized_without_aliasing():
    raw = {
        "enabled": True,
        "budget_id": "budget-a",
        "reservation_compute_hours": 2,
        "reservation_lease_seconds": 30,
        "resources": {"cpu_cores": 2, "memory_gib": 1, "gpu_count": 0},
        "limits": {
            "max_compute_hours": 4,
            "max_candidate_compute_hours": 1.5,
            "max_worker_leases": 2,
            "max_cpu_cores": 4,
            "max_memory_gib": 8,
            "max_gpu_count": 1,
            "max_provider_attempts": 9,
            "max_tokens": 100,
            "max_cost_microusd": 500,
        },
        "checkpoint_policy": {
            "every_operation": True,
            "retention": "latest_and_event_stream",
        },
    }

    normalized = normalize_compute_budget_config(raw, run_id="run-a")

    assert normalized["reservation_compute_hours"] == 2.0
    assert normalized["reservation_lease_seconds"] == 30.0
    assert normalized["resources"] == {"cpu_cores": 2.0, "memory_gib": 1.0, "gpu_count": 0.0}
    assert normalized["limits"]["max_worker_leases"] == 2
    raw["resources"]["cpu_cores"] = 99
    raw["limits"]["max_tokens"] = 999
    assert normalized["resources"]["cpu_cores"] == 2.0
    assert normalized["limits"]["max_tokens"] == 100


def test_disabled_compute_budget_is_visible_but_has_no_active_limits():
    normalized = _normalize({"enabled": False}, run_id="run-disabled")

    assert normalized["enabled"] is False
    assert all(value is None for value in normalized["limits"].values())


def test_canonical_hash_uses_normalized_json_not_mapping_insertion_order():
    first = normalize_compute_budget_config(
        {"enabled": True, "resources": {"cpu_cores": 1}},
        run_id="run-hash",
    )
    second = normalize_compute_budget_config(
        {
            "checkpoint_policy": {"retention": "latest_and_event_stream", "every_operation": True},
            "limits": {"max_worker_leases": 1},
            "resources": {"gpu_count": 0.0, "memory_gib": 0.0, "cpu_cores": 1.0},
            "reservation_lease_seconds": 3600.0,
            "reservation_compute_hours": 0.001,
            "budget_id": "run-hash",
            "enabled": True,
        },
        run_id="different-run-is-ignored-by-explicit-id",
    )

    assert first == second
    assert compute_budget_config_sha256(first) == compute_budget_config_sha256(second)
    assert json.dumps(first, allow_nan=False)


@pytest.mark.parametrize(
    "value",
    [
        {"enabled": True, "unknown": 1},
        {"enabled": True, "resources": {"cpu_cores": 1, "unknown": 2}},
        {"enabled": True, "limits": {"max_tokens": 1, "unknown": 2}},
        {"enabled": True, "checkpoint_policy": {"every_operation": True, "unknown": 1}},
    ],
)
def test_rejects_unknown_compute_budget_fields(value):
    with pytest.raises(ComputeBudgetConfigError, match="unknown field"):
        _normalize(value, run_id="run-unknown")


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("enabled", 1),
        ("reservation_compute_hours", True),
        ("reservation_lease_seconds", False),
        ("resources.cpu_cores", True),
        ("limits.max_compute_hours", True),
        ("limits.max_worker_leases", 1.0),
        ("limits.max_tokens", True),
        ("checkpoint_policy.every_operation", 1),
    ],
)
def test_rejects_boolean_or_float_integer_compute_budget_values(path, value):
    data = {"enabled": True}
    if path.startswith("resources."):
        data["resources"] = {path.split(".", 1)[1]: value}
    elif path.startswith("limits."):
        data["limits"] = {path.split(".", 1)[1]: value}
    elif path.startswith("checkpoint_policy."):
        data["checkpoint_policy"] = {path.split(".", 1)[1]: value}
    else:
        data[path] = value

    with pytest.raises(ComputeBudgetConfigError, match=path.split(".")[-1]):
        _normalize(data, run_id="run-types")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reservation_compute_hours", 0),
        ("reservation_compute_hours", -0.1),
        ("reservation_lease_seconds", 0),
        ("reservation_lease_seconds", -1),
        ("resources.cpu_cores", -1),
        ("limits.max_compute_hours", -1),
        ("limits.max_worker_leases", -1),
    ],
)
def test_rejects_non_positive_reservations_and_negative_capacity(field, value):
    data = {"enabled": True}
    if "." in field:
        section, name = field.split(".", 1)
        data[section] = {name: value}
    else:
        data[field] = value

    with pytest.raises(ComputeBudgetConfigError):
        _normalize(data, run_id="run-numbers")


@pytest.mark.parametrize(
    "value",
    [
        {"enabled": True, "reservation_compute_hours": math.nan},
        {"enabled": True, "reservation_lease_seconds": math.inf},
        {"enabled": True, "resources": {"memory_gib": math.nan}},
        {"enabled": True, "limits": {"max_cpu_cores": math.inf}},
    ],
)
def test_rejects_non_finite_numbers(value):
    with pytest.raises(ComputeBudgetConfigError, match="finite"):
        _normalize(value, run_id="run-finite")


@pytest.mark.parametrize(
    "value",
    [
        {"enabled": True, "budget_id": "../budget"},
        {"enabled": True, "budget_id": "bad id"},
        {
            "enabled": True,
            "budget_id": "api_key=sk-FAKE-placeholder-not-a-real-key",
        },  # pragma: allowlist secret
    ],
)
def test_rejects_unsafe_or_global_budget_identity(value):
    with pytest.raises(ComputeBudgetConfigError, match="budget_id"):
        _normalize(value, run_id="run-safe")


# Obviously fake, token-shaped value: it matches the identifier pattern, so it
# is rejected only because redaction recognizes it as credential-like.
_FAKE_TOKEN_ID = "sk-FAKEplaceholder0000000000000000"  # pragma: allowlist secret


@pytest.mark.parametrize("field", ["budget_id", "run_id"])
def test_rejects_credential_shaped_identity_without_echoing_it(field):
    value = {"enabled": True}
    run_id = "run-redact"
    if field == "budget_id":
        value["budget_id"] = _FAKE_TOKEN_ID
    else:
        run_id = _FAKE_TOKEN_ID

    with pytest.raises(ComputeBudgetConfigError, match=field) as excinfo:
        _normalize(value, run_id=run_id)
    assert _FAKE_TOKEN_ID not in str(excinfo.value)


def test_normalized_config_and_hash_contain_only_safe_identity():
    normalized = _normalize({"enabled": True, "budget_id": "budget-a"}, run_id="run-a")
    digest = compute_budget_config_sha256(normalized)

    assert len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest)
    assert digest == compute_budget_config_sha256(copy.deepcopy(normalized))
    assert "run-a" not in json.dumps(normalized)


def test_rejects_disabled_budget_with_any_active_limit():
    with pytest.raises(ComputeBudgetConfigError, match="enabled is false"):
        _normalize(
            {"enabled": False, "limits": {"max_tokens": 1}},
            run_id="run-disabled-limit",
        )


def test_explicit_default_budget_identity_is_preserved_as_user_choice():
    normalized = _normalize(
        {"enabled": True, "budget_id": "default"},
        run_id="run-explicit-default",
    )

    assert normalized["budget_id"] == "default"


def test_rejects_missing_enabled_and_bad_checkpoint_retention():
    with pytest.raises(ComputeBudgetConfigError, match="enabled is required"):
        _normalize({}, run_id="run-missing")
    with pytest.raises(ComputeBudgetConfigError, match="retention"):
        _normalize(
            {"enabled": True, "checkpoint_policy": {"retention": "all"}},
            run_id="run-retention",
        )


def test_enabled_budget_requires_checkpoint_every_operation():
    with pytest.raises(ComputeBudgetConfigError, match="every_operation must be true"):
        _normalize(
            {"enabled": True, "checkpoint_policy": {"every_operation": False}},
            run_id="run-checkpoint-required",
        )


def test_hash_rejects_non_mapping_values_and_is_strict_json():
    with pytest.raises(ComputeBudgetConfigError, match="mapping or null"):
        compute_budget_config_sha256([])
    with pytest.raises(ComputeBudgetConfigError, match="strict JSON"):
        compute_budget_config_sha256({"bad": float("nan")})


def test_rejects_integer_that_overflows_finite_float_conversion():
    with pytest.raises(ComputeBudgetConfigError, match="finite number"):
        _normalize(
            {"enabled": True, "reservation_compute_hours": 10**10000},
            run_id="run-huge-int",
        )
