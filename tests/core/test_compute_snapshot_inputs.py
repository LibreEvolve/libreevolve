"""Malformed persisted compute snapshots fail with field-specific errors."""

import copy
import sys

import pytest

from libreevolve.core.compute_budget import (
    ComputeBudget,
    ComputeBudgetLimits,
    ComputeBudgetSnapshotError,
    ResourceRequest,
    validate_compute_budget_snapshot,
)


def _active_snapshot():
    budget = ComputeBudget(
        ComputeBudgetLimits(
            max_compute_hours=8.0,
            max_candidate_compute_hours=8.0,
            max_worker_leases=2,
            max_cpu_cores=8.0,
            max_memory_gib=16.0,
        ),
        budget_id="snapshot-inputs",
        clock=lambda: 3.0,
    )
    lease_id = budget.reserve(
        "candidate-a",
        2.0,
        resources=ResourceRequest(cpu_cores=2.0, memory_gib=4.0),
        lease_id="lease-a",
        now=1.0,
    )
    budget.start(lease_id, now=2.0)
    return budget.snapshot(), budget


@pytest.mark.parametrize("bad_clock_source", [[], {}, {"custom": True}])
@pytest.mark.parametrize("restore", [False, True], ids=["validate", "restore"])
def test_container_clock_source_is_rejected_without_mutating_input(
    bad_clock_source, restore
):
    snapshot, _ = _active_snapshot()
    snapshot["clock_source"] = bad_clock_source
    original = copy.deepcopy(snapshot)

    with pytest.raises(ComputeBudgetSnapshotError, match="clock_source"):
        if restore:
            ComputeBudget.from_snapshot(snapshot, clock=lambda: 3.0)
        else:
            validate_compute_budget_snapshot(snapshot)

    assert snapshot == original


@pytest.mark.parametrize(
    ("path", "field"),
    [
        (("leases", 0, "resources", "cpu_cores"), r"leases\[0\].resources.cpu_cores"),
        (("leases", 0, "created_at"), r"leases\[0\].created_at"),
        (("events", 0, "at"), r"events\[0\].at"),
    ],
)
@pytest.mark.parametrize("restore", [False, True], ids=["validate", "restore"])
def test_oversized_nested_numbers_are_rejected_without_mutating_input(
    path, field, restore
):
    snapshot, _ = _active_snapshot()
    node = snapshot
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = 10**10000
    original = copy.deepcopy(snapshot)

    with pytest.raises(ComputeBudgetSnapshotError, match=field):
        if restore:
            ComputeBudget.from_snapshot(snapshot, clock=lambda: 3.0)
        else:
            validate_compute_budget_snapshot(snapshot)

    assert snapshot == original


@pytest.mark.parametrize("field", ["shard_index", "shard_count", "shard_seed"])
@pytest.mark.parametrize("restore", [False, True], ids=["validate", "restore"])
def test_oversized_shard_integers_are_rejected_without_mutating_input(field, restore):
    snapshot, _ = _active_snapshot()
    lease = snapshot["leases"][0]
    huge = 10**1000
    if field == "shard_index":
        lease["shard_count"] = huge + 1
    lease[field] = huge
    original = copy.deepcopy(snapshot)
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        with pytest.raises(ComputeBudgetSnapshotError, match=rf"leases\[0\]\.{field}"):
            if restore:
                ComputeBudget.from_snapshot(snapshot, clock=lambda: 3.0)
            else:
                validate_compute_budget_snapshot(snapshot)
    finally:
        sys.set_int_max_str_digits(previous_limit)
    assert snapshot == original


def test_valid_custom_clock_snapshot_restores_outstanding_resources():
    snapshot, budget = _active_snapshot()
    assert snapshot["clock_source"] == "custom"
    before = copy.deepcopy(snapshot)

    validated = validate_compute_budget_snapshot(snapshot)
    restored = ComputeBudget.from_snapshot(
        snapshot,
        clock=lambda: 3.0,
        expected_clock_domain=budget.clock_domain,
    )

    assert snapshot == before
    assert validated == before
    assert restored.snapshot() == before
    assert restored.snapshot()["reserved"] == before["reserved"]
    assert restored.lease("lease-a")["state"] == "running"


@pytest.mark.parametrize(
    ("path", "field"),
    [
        (("leases", 0, "state"), r"leases\[0\].state"),
        (("events", 0, "kind"), r"events\[0\].kind"),
        (("events", 0, "state"), r"events\[0\].state"),
    ],
)
@pytest.mark.parametrize("bad_value", [[], {}, {"tag": "running"}])
@pytest.mark.parametrize("restore", [False, True], ids=["validate", "restore"])
def test_unhashable_state_and_kind_values_are_rejected_atomically(
    path, field, bad_value, restore
):
    snapshot, _ = _active_snapshot()
    node = snapshot
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = bad_value
    original = copy.deepcopy(snapshot)

    with pytest.raises(ComputeBudgetSnapshotError, match=field):
        if restore:
            ComputeBudget.from_snapshot(snapshot, clock=lambda: 3.0)
        else:
            validate_compute_budget_snapshot(snapshot)

    assert snapshot == original
