import copy

import pytest

from libreevolve.core import compute_budget as compute_budget_module
from libreevolve.core.compute_budget import (
    ComputeBudget,
    ComputeBudgetLimitExceeded,
    ComputeBudgetLimits,
    ComputeBudgetStateError,
    ResourceRequest,
    Spend,
    validate_compute_budget_snapshot,
)


def test_lease_lifecycle_round_trips_with_strict_snapshot():
    limits = ComputeBudgetLimits(
        max_compute_hours=4.0,
        max_candidate_compute_hours=3.0,
        max_worker_leases=2,
        max_cpu_cores=4.0,
        max_memory_gib=8.0,
        max_provider_attempts=10,
        max_tokens=1000,
        max_cost_microusd=500,
    )
    budget = ComputeBudget(limits, budget_id="run", clock=lambda: 5.0)
    lease_id = budget.reserve(
        "candidate",
        1.0,
        resources=ResourceRequest(cpu_cores=2, memory_gib=1),
        spend=Spend(provider_attempts=1, tokens=100, cost_microusd=10),
        mutation_chain_depth=2,
        shard_index=0,
        shard_count=2,
        shard_seed=7,
        lease_id="lease-a",
        now=1.0,
    )
    budget.start(lease_id, now=2.0)
    budget.checkpoint(lease_id, "a" * 64, now=3.0)
    budget.resume(lease_id, lease_seconds=20, now=4.0)
    budget.settle(
        lease_id,
        compute_hours=0.75,
        spend=Spend(provider_attempts=2, tokens=80, cost_microusd=8),
        reason="worker completed",
        now=5.0,
    )

    snapshot = budget.snapshot()
    assert snapshot["reserved"]["compute_hours"] == 0
    assert snapshot["consumed"] == {
        "compute_hours": 0.75,
        "spend": {"provider_attempts": 2, "tokens": 80, "cost_microusd": 8},
        "evaluations": 1,
    }
    assert [event["kind"] for event in snapshot["events"]] == [
        "lease_reserved",
        "lease_started",
        "lease_checkpointed",
        "lease_resumed",
        "lease_settled",
    ]
    restored = ComputeBudget.from_snapshot(
        snapshot,
        expected_limits=limits,
        clock=lambda: 5.0,
        expected_clock_domain=budget.clock_domain,
    )
    assert restored.snapshot() == snapshot


def test_settlement_records_post_call_overrun_and_blocks_new_dispatch():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=1.0, max_provider_attempts=1),
        budget_id="overrun",
        clock=lambda: 1.0,
    )
    lease_id = budget.reserve(
        "candidate",
        0.5,
        spend=Spend(provider_attempts=1),
        lease_id="lease-a",
        now=0.0,
    )
    budget.settle(
        lease_id,
        compute_hours=1.25,
        spend=Spend(provider_attempts=3),
        now=1.0,
    )

    snapshot = budget.snapshot()
    assert snapshot["consumed"]["compute_hours"] == 1.25
    assert snapshot["consumed"]["spend"]["provider_attempts"] == 3
    assert (
        ComputeBudget.from_snapshot(
            snapshot,
            clock=lambda: 1.0,
            expected_clock_domain=budget.clock_domain,
        ).snapshot()
        == snapshot
    )
    with pytest.raises(ComputeBudgetLimitExceeded, match="max_compute_hours"):
        budget.reserve("next", 0.0, lease_id="lease-b", now=1.0)


def test_overrun_snapshot_keeps_other_reservations_and_restores():
    budget = ComputeBudget(
        ComputeBudgetLimits(
            max_compute_hours=10.0,
            max_candidate_compute_hours=10.0,
            max_provider_attempts=10,
        ),
        budget_id="concurrent-overrun",
        clock=lambda: 1.0,
    )
    first = budget.reserve(
        "candidate",
        5.0,
        spend=Spend(provider_attempts=5),
        shard_index=0,
        shard_count=2,
        lease_id="lease-a",
        now=0.0,
    )
    budget.reserve(
        "candidate",
        5.0,
        spend=Spend(provider_attempts=5),
        shard_index=1,
        shard_count=2,
        lease_id="lease-b",
        now=0.0,
    )
    budget.settle(
        first,
        compute_hours=6.0,
        spend=Spend(provider_attempts=6),
        now=1.0,
    )

    snapshot = budget.snapshot()
    assert snapshot["consumed"]["compute_hours"] == 6.0
    assert snapshot["reserved"]["compute_hours"] == 5.0
    assert snapshot["consumed"]["spend"]["provider_attempts"] == 6
    assert snapshot["reserved"]["spend"]["provider_attempts"] == 5
    assert (
        ComputeBudget.from_snapshot(
            snapshot,
            clock=lambda: 1.0,
            expected_clock_domain=budget.clock_domain,
        ).snapshot()
        == snapshot
    )


def test_expired_lease_keeps_unknown_worker_reservation_until_reconcile():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=2.0, max_worker_leases=1),
        budget_id="expiry",
    )
    lease_id = budget.reserve(
        "candidate",
        1.0,
        lease_seconds=1.0,
        lease_id="lease-a",
        now=0.0,
    )
    assert budget.expire(now=2.0) == [lease_id]
    assert budget.lease(lease_id)["state"] == "expired"
    assert budget.reserved_lease_count == 1
    assert budget.snapshot()["reserved"]["compute_hours"] == 1.0
    with pytest.raises(ComputeBudgetLimitExceeded, match="max_worker_leases"):
        budget.reserve("next", 0.1, lease_id="lease-b", now=2.0)

    budget.reconcile(lease_id, compute_hours=0.25, now=3.0)
    assert budget.reserved_lease_count == 0
    assert budget.snapshot()["reserved"]["compute_hours"] == 0
    assert budget.snapshot()["consumed"]["compute_hours"] == 0.25
    budget.reserve("next", 0.1, lease_id="lease-b", now=3.0)


def test_invalid_terminal_reason_is_rejected_before_expiry_mutation():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=2.0),
        budget_id="validation",
        clock=lambda: 0.0,
    )
    lease_id = budget.reserve(
        "candidate", 1.0, lease_seconds=1.0, lease_id="lease-a", now=0.0
    )
    before = copy.deepcopy(budget.snapshot_without_validation())

    with pytest.raises(ValueError, match="terminal_reason"):
        budget.settle(lease_id, reason="", now=2.0)

    assert budget.snapshot_without_validation() == before
    budget.expire(now=2.0)
    before_reconcile = copy.deepcopy(budget.snapshot_without_validation())
    with pytest.raises(ValueError, match="terminal_reason"):
        budget.reconcile(lease_id, reason="", now=3.0)
    assert budget.snapshot_without_validation() == before_reconcile
    with pytest.raises(ComputeBudgetStateError):
        budget.settle(lease_id, reason="cleanup", now=3.0)


def test_snapshot_validator_rejects_tampering_and_returns_a_copy():
    budget = ComputeBudget(ComputeBudgetLimits(max_compute_hours=2.0), budget_id="strict")
    lease_id = budget.reserve("candidate", 1.0, lease_id="lease-a", now=0.0)
    snapshot = budget.snapshot()
    validated = validate_compute_budget_snapshot(snapshot)
    validated["leases"][0]["state"] = "running"
    assert snapshot["leases"][0]["state"] == "queued"

    tampered = copy.deepcopy(snapshot)
    tampered["reserved"]["compute_hours"] = 0.0
    with pytest.raises(ValueError, match="reserved totals"):
        validate_compute_budget_snapshot(tampered)

    budget.settle(lease_id, now=1.0)


def test_snapshot_totals_and_shard_identity_are_derived_from_terminal_leases():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="derived",
        clock=lambda: 1.0,
    )
    lease_id = budget.reserve("candidate", 1.0, lease_id="lease-a", now=0.0)
    budget.settle(lease_id, compute_hours=1.0, now=1.0)
    snapshot = budget.snapshot()

    forged = copy.deepcopy(snapshot)
    forged["consumed"]["compute_hours"] = 0.0
    forged["candidate_totals"][0]["compute_hours"] = 0.0
    with pytest.raises(ValueError, match="terminal compute"):
        validate_compute_budget_snapshot(forged)

    forged = copy.deepcopy(snapshot)
    forged["candidate_totals"][0]["candidate_id"] = "other"
    with pytest.raises(ValueError, match="terminal lease identities"):
        validate_compute_budget_snapshot(forged)


def test_snapshot_replays_reservation_admission_before_allowing_overrun_capacity():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=10.0),
        budget_id="admission-replay",
        clock=lambda: 1.0,
    )
    first = budget.reserve("candidate-a", 5.0, lease_id="lease-a", now=0.0)
    budget.reserve("candidate-b", 5.0, lease_id="lease-b", now=0.0)
    budget.settle(first, compute_hours=6.0, now=1.0)
    snapshot = budget.snapshot()

    forged = copy.deepcopy(snapshot)
    forged["leases"][1]["compute_hours_reserved"] = 100.0
    forged["reserved"]["compute_hours"] = 100.0
    with pytest.raises(ValueError, match="lifecycle events"):
        validate_compute_budget_snapshot(forged)

    forged = copy.deepcopy(snapshot)
    forged["events"][1]["compute_hours"] = 100.0
    forged["leases"][1]["compute_hours_reserved"] = 100.0
    forged["reserved"]["compute_hours"] = 100.0
    with pytest.raises(ValueError, match="reservation history"):
        validate_compute_budget_snapshot(forged)


def test_snapshot_binds_event_details_and_timestamps_to_lease_replay():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="event-binding",
        clock=lambda: 5.0,
    )
    lease_id = budget.reserve("candidate", 1.0, lease_id="lease-a", now=1.0)
    budget.start(lease_id, now=2.0)
    budget.checkpoint(lease_id, "a" * 64, now=3.0)
    budget.settle(lease_id, now=4.0)
    snapshot = budget.snapshot()

    forged = copy.deepcopy(snapshot)
    forged["events"][-1]["compute_hours"] = 0.0
    with pytest.raises(ValueError, match="lifecycle events"):
        validate_compute_budget_snapshot(forged)

    forged = copy.deepcopy(snapshot)
    forged["events"][2]["checkpoint_id"] = "b" * 64
    with pytest.raises(ValueError, match="lifecycle events"):
        validate_compute_budget_snapshot(forged)

    forged = copy.deepcopy(snapshot)
    forged["events"][-1]["at"] = 2.5
    forged["clock_reference"] = 3.0
    with pytest.raises(ValueError, match="timestamp"):
        validate_compute_budget_snapshot(forged)

    forged = copy.deepcopy(snapshot)
    forged["clock_reference"] = 2.0
    with pytest.raises(ValueError, match="clock_reference"):
        validate_compute_budget_snapshot(forged)


def test_restore_requires_safe_clock_domain_and_expires_due_leases():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="clock-domain",
        clock=lambda: 100.0,
    )
    lease_id = budget.reserve("candidate", 1.0, lease_id="lease-a")
    snapshot = budget.snapshot()
    with pytest.raises(ValueError, match="custom-clock"):
        ComputeBudget.from_snapshot(snapshot)
    with pytest.raises(ValueError, match="moved backwards"):
        ComputeBudget.from_snapshot(
            snapshot,
            clock=lambda: 0.0,
            expected_clock_domain=budget.clock_domain,
        )
    restored = ComputeBudget.from_snapshot(
        snapshot,
        clock=lambda: 100.0,
        expected_clock_domain=budget.clock_domain,
    )
    assert restored.lease(lease_id)["state"] == "queued"

    due = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="clock-expired",
        clock=lambda: 0.0,
    )
    due_id = due.reserve(
        "candidate", 1.0, lease_seconds=1.0, lease_id="lease-due", now=0.0
    )
    restored_due = ComputeBudget.from_snapshot(
        due.snapshot(),
        clock=lambda: 2.0,
        expected_clock_domain=due.clock_domain,
    )
    assert restored_due.lease(due_id)["state"] == "expired"
    assert restored_due.snapshot()["reserved"]["compute_hours"] == 1.0


def test_terminal_restore_preserves_clock_contract_for_future_events():
    clock_value = 10**12
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="terminal-clock-domain",
        clock=lambda: clock_value,
    )
    lease_id = budget.reserve(
        "candidate",
        1.0,
        lease_seconds=20.0,
        lease_id="lease-a",
        now=clock_value - 10.0,
    )
    budget.settle(lease_id, now=clock_value - 1.0)
    snapshot = budget.snapshot()

    with pytest.raises(ValueError, match="custom-clock"):
        ComputeBudget.from_snapshot(snapshot)
    with pytest.raises(ValueError, match="moved backwards"):
        ComputeBudget.from_snapshot(
            snapshot,
            clock=lambda: 0.0,
            expected_clock_domain=budget.clock_domain,
        )
    restored = ComputeBudget.from_snapshot(
        snapshot,
        clock=lambda: clock_value,
        expected_clock_domain=budget.clock_domain,
    )
    assert restored.snapshot() == snapshot
    restored.reserve("next", 0.0, lease_id="lease-b", now=clock_value + 1.0)
    assert restored.snapshot()["clock_source"] == "custom"
    assert restored.snapshot()["clock_domain"] == budget.clock_domain


def test_successful_lifecycle_operations_keep_snapshots_valid():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="valid-after-each-operation",
        clock=lambda: 10.0,
    )

    def assert_valid() -> None:
        snapshot = budget.snapshot()
        assert validate_compute_budget_snapshot(snapshot) == snapshot

    lease_id = budget.reserve("candidate", 1.0, lease_id="lease-a", now=0.0)
    assert_valid()
    budget.start(lease_id, now=1.0)
    assert_valid()
    budget.checkpoint(lease_id, "a" * 64, now=2.0)
    assert_valid()
    budget.resume(lease_id, lease_seconds=20.0, now=3.0)
    assert_valid()
    budget.settle(lease_id, now=4.0)
    assert_valid()


def test_backward_operation_timestamps_are_rejected_atomically():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="backward-time",
        clock=lambda: 10.0,
    )
    lease_id = budget.reserve("candidate", 1.0, lease_id="lease-a", now=10.0)
    before = budget.snapshot_without_validation()

    with pytest.raises(ComputeBudgetStateError, match="moved backwards"):
        budget.start(lease_id, now=5.0)
    assert budget.snapshot() == before

    clock_values = iter((19.0,))
    moving = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="backward-clock-callable",
        clock=lambda: next(clock_values),
    )
    moving_id = moving.reserve("candidate", 1.0, lease_id="lease-a", now=20.0)
    before_moving = moving.snapshot_without_validation()
    with pytest.raises(ComputeBudgetStateError, match="moved backwards"):
        moving.start(moving_id)
    assert moving.snapshot() == before_moving


def test_failed_mutations_do_not_expire_unrelated_overdue_leases():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=10.0),
        budget_id="atomic-failure",
        clock=lambda: 10.0,
    )
    budget.reserve(
        "overdue",
        1.0,
        lease_seconds=1.0,
        lease_id="lease-overdue",
        now=0.0,
    )
    budget.reserve(
        "target",
        1.0,
        lease_seconds=100.0,
        lease_id="lease-target",
        now=0.0,
    )
    before = budget.snapshot_without_validation()
    invalid_operations = (
        lambda: budget.reserve("", 0.0, lease_id="lease-new", now=2.0),
        lambda: budget.start("missing", now=2.0),
        lambda: budget.checkpoint("missing", "a" * 64, now=2.0),
        lambda: budget.resume("missing", now=2.0),
        lambda: budget.settle("missing", now=2.0),
        lambda: budget.reconcile("missing", now=2.0),
    )
    for operation in invalid_operations:
        with pytest.raises(ValueError):
            operation()
        assert budget.snapshot() == before


def test_reconcile_retry_is_idempotent_and_conflicts_are_rejected():
    budget = ComputeBudget(
        ComputeBudgetLimits(max_compute_hours=4.0),
        budget_id="reconcile-retry",
        clock=lambda: 3.0,
    )
    lease_id = budget.reserve(
        "candidate", 1.0, lease_seconds=1.0, lease_id="lease-a", now=0.0
    )
    budget.expire(now=2.0)
    budget.reconcile(
        lease_id,
        compute_hours=0.25,
        spend=Spend(tokens=10),
        reason="worker stopped",
        now=3.0,
    )
    before_retry = budget.snapshot()
    budget.reconcile(
        lease_id,
        compute_hours=0.25,
        spend=Spend(tokens=10),
        reason="worker stopped",
        now=4.0,
    )
    assert budget.snapshot() == before_retry
    with pytest.raises(ValueError, match="conflicts"):
        budget.reconcile(
            lease_id,
            compute_hours=0.5,
            spend=Spend(tokens=10),
            reason="worker stopped",
            now=4.0,
        )


def test_snapshot_checks_candidate_limits_for_unsettled_candidates():
    budget = ComputeBudget(
        ComputeBudgetLimits(), budget_id="active-candidate", clock=lambda: 0.0
    )
    budget.reserve("fresh", 2.0, lease_id="lease-a", now=0.0)
    forged = budget.snapshot()
    forged["limits"]["max_candidate_compute_hours"] = 1.0
    with pytest.raises(ValueError, match="max_candidate_compute_hours"):
        validate_compute_budget_snapshot(forged)


def _assert_post_event_failure_is_atomic(budget, operation):
    before = budget.snapshot_without_validation()
    before_expiry_heap = sorted(budget._expiry_heap)
    before_expiry_visits = budget.expiration_index_visits
    original_append_event = budget._append_event

    def append_then_fail(*args, **kwargs):
        original_append_event(*args, **kwargs)
        raise RuntimeError("injected post-event failure")

    budget._append_event = append_then_fail
    with pytest.raises(RuntimeError, match="post-event"):
        operation()
    assert budget.snapshot_without_validation() == before
    assert sorted(budget._expiry_heap) == before_expiry_heap
    assert budget.expiration_index_visits == before_expiry_visits
    assert budget._expiry_positions == {
        lease_id: index for index, (_, lease_id) in enumerate(budget._expiry_heap)
    }


def test_all_mutating_apis_rollback_post_event_faults_and_overdue_peers():
    reserve_budget = ComputeBudget(ComputeBudgetLimits(), budget_id="fault-reserve")
    reserve_budget.reserve(
        "overdue", 0.1, lease_seconds=1.0, lease_id="lease-overdue", now=0.0
    )

    start_budget = ComputeBudget(ComputeBudgetLimits(), budget_id="fault-start")
    start_budget.reserve("candidate", 0.1, lease_id="lease-start", now=0.0)

    checkpoint_budget = ComputeBudget(
        ComputeBudgetLimits(), budget_id="fault-checkpoint"
    )
    checkpoint_id = checkpoint_budget.reserve(
        "candidate", 0.1, lease_id="lease-checkpoint", now=0.0
    )
    checkpoint_budget.start(checkpoint_id, now=1.0)

    resume_budget = ComputeBudget(ComputeBudgetLimits(), budget_id="fault-resume")
    resume_id = resume_budget.reserve(
        "candidate", 0.1, lease_id="lease-resume", now=0.0
    )
    resume_budget.start(resume_id, now=1.0)
    resume_budget.checkpoint(resume_id, "a" * 64, now=2.0)

    expire_budget = ComputeBudget(ComputeBudgetLimits(), budget_id="fault-expire")
    expire_budget.reserve(
        "candidate", 0.1, lease_seconds=1.0, lease_id="lease-expire", now=0.0
    )

    settle_budget = ComputeBudget(ComputeBudgetLimits(), budget_id="fault-settle")
    settle_id = settle_budget.reserve(
        "candidate", 0.1, lease_id="lease-settle", now=0.0
    )

    reconcile_budget = ComputeBudget(
        ComputeBudgetLimits(), budget_id="fault-reconcile"
    )
    reconcile_id = reconcile_budget.reserve(
        "candidate", 0.1, lease_seconds=1.0, lease_id="lease-reconcile", now=0.0
    )
    reconcile_budget.expire(now=2.0)

    cases = (
        (reserve_budget, lambda: reserve_budget.reserve("new", 0.1, lease_id="lease-new", now=2.0)),
        (start_budget, lambda: start_budget.start("lease-start", now=1.0)),
        (
            checkpoint_budget,
            lambda: checkpoint_budget.checkpoint(checkpoint_id, "b" * 64, now=2.0),
        ),
        (resume_budget, lambda: resume_budget.resume(resume_id, now=3.0)),
        (expire_budget, lambda: expire_budget.expire(now=2.0)),
        (settle_budget, lambda: settle_budget.settle(settle_id, now=1.0)),
        (
            reconcile_budget,
            lambda: reconcile_budget.reconcile(reconcile_id, compute_hours=0.05, now=3.0),
        ),
    )
    for budget, operation in cases:
        _assert_post_event_failure_is_atomic(budget, operation)


@pytest.mark.parametrize("cycles", [500, 1000, 2000])
def test_atomic_rollback_scales_without_copying_event_history(monkeypatch, cycles):
    budget = ComputeBudget(
        ComputeBudgetLimits(), budget_id=f"journal-{cycles}", clock=lambda: 0.0
    )
    lease_id = budget.reserve(
        "candidate",
        0.0,
        lease_seconds=10_000_000.0,
        lease_id="lease-a",
        now=0.0,
    )
    budget.start(lease_id, now=1.0)
    for cycle in range(cycles):
        budget.checkpoint(lease_id, f"{cycle:064x}", now=2.0 * cycle + 2.0)
        budget.resume(lease_id, now=2.0 * cycle + 3.0)

    before = budget.snapshot_without_validation()
    original_deepcopy = compute_budget_module.deepcopy
    original_copy_lease_record = compute_budget_module._copy_lease_record
    deepcopy_calls = 0
    lease_copies = 0

    def count_deepcopy(value):
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return original_deepcopy(value)

    def count_lease_copy(value):
        nonlocal lease_copies
        lease_copies += 1
        return original_copy_lease_record(value)

    original_append_event = budget._append_event

    def append_then_fail(*args, **kwargs):
        original_append_event(*args, **kwargs)
        raise RuntimeError("injected scaling failure")

    monkeypatch.setattr(compute_budget_module, "deepcopy", count_deepcopy)
    monkeypatch.setattr(compute_budget_module, "_copy_lease_record", count_lease_copy)
    monkeypatch.setattr(budget, "_append_event", append_then_fail)
    with pytest.raises(RuntimeError, match="scaling"):
        budget.checkpoint(lease_id, "f" * 64, now=2.0 * cycles + 2.0)
    monkeypatch.undo()

    assert deepcopy_calls == 0
    assert lease_copies == 1
    assert budget.snapshot_without_validation() == before


def test_expiration_index_replaces_renewed_deadline_and_rebuilds_on_restore():
    budget = ComputeBudget(
        ComputeBudgetLimits(), budget_id="stale-expiry", clock=lambda: 0.0
    )
    lease_id = budget.reserve(
        "candidate",
        0.1,
        lease_seconds=1.0,
        lease_id="lease-a",
        now=0.0,
    )
    budget.start(lease_id, now=0.1)
    budget.checkpoint(lease_id, "a" * 64, now=0.2)
    budget.resume(lease_id, lease_seconds=10.0, now=0.3)

    visits_before = budget.expiration_index_visits
    assert budget._expiry_heap == [(10.3, lease_id)]
    assert budget.expire(now=2.0) == []
    assert budget.lease(lease_id)["state"] == "running"
    assert budget.expiration_index_visits == visits_before
    assert [event["kind"] for event in budget.snapshot()["events"]].count(
        "lease_expired"
    ) == 0

    snapshot = budget.snapshot()
    restored = ComputeBudget.from_snapshot(
        snapshot,
        clock=lambda: 2.0,
        expected_clock_domain=budget.clock_domain,
    )
    assert restored.expiration_index_visits == 0
    assert restored.expire(now=2.0) == []
    assert restored.expiration_index_visits == 0
    assert restored.expire(now=11.0) == [lease_id]
    assert restored._expiry_heap == []
    assert restored._expiry_positions == {}
    assert [event["kind"] for event in restored.snapshot()["events"]].count(
        "lease_expired"
    ) == 1


def test_expiration_index_preserves_sorted_expiry_event_order():
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="expiry-order")
    budget.reserve(
        "candidate-z", 0.1, lease_seconds=1.0, lease_id="lease-z", now=0.0
    )
    budget.reserve(
        "candidate-a", 0.1, lease_seconds=2.0, lease_id="lease-a", now=0.0
    )

    assert budget.expire(now=3.0) == ["lease-a", "lease-z"]
    assert [event["lease_id"] for event in budget.snapshot()["events"][-2:]] == [
        "lease-a",
        "lease-z",
    ]


@pytest.mark.parametrize("operation_count", [500, 1000, 2000])
def test_expiration_index_common_path_visits_no_unexpired_leases(operation_count):
    budget = ComputeBudget(
        ComputeBudgetLimits(), budget_id=f"expiry-scale-{operation_count}"
    )
    template_id = budget.reserve(
        "template",
        0.0,
        lease_seconds=1_000_000.0,
        lease_id="lease-template",
        now=0.0,
    )
    template = budget._leases[template_id]
    # Clone one valid internal record so this probe isolates expiry-index work
    # from the intentionally linear admission checks in reserve().
    budget._leases = {}
    for index in range(operation_count):
        lease_id = f"lease-{index:04d}"
        record = compute_budget_module._copy_lease_record(template)
        record["lease_id"] = lease_id
        record["candidate_id"] = f"candidate-{index}"
        budget._leases[lease_id] = record
    budget._events = []
    budget._rebuild_expiry_index()

    before = budget.expiration_index_visits
    for _ in range(operation_count):
        assert budget.expire(now=1.0) == []
    assert budget.expiration_index_visits - before == 0


@pytest.mark.parametrize("cycles", [500, 1000, 2000])
def test_expiration_index_memory_tracks_live_lease_during_long_renewals(cycles):
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="bounded-renewals")
    lease_id = budget.reserve("candidate", 0.0, lease_seconds=10_000_000, now=0.0)
    budget.start(lease_id, now=1.0)
    for index in range(cycles):
        budget.checkpoint(lease_id, "a" * 64, now=2.0 * index + 2.0)
        budget.resume(lease_id, lease_seconds=10_000_000, now=2.0 * index + 3.0)
        assert len(budget._expiry_heap) == len(budget._expiry_positions) == 1
    assert budget.expiration_index_visits == 0
    budget.settle(lease_id, now=2.0 * cycles + 4.0)
    assert budget._expiry_heap == []
    assert budget._expiry_positions == {}
    assert budget.active_lease_count == 0


@pytest.mark.parametrize("count", [500, 1000, 2000])
def test_settled_long_leases_leave_no_expiry_index_storage(count):
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="bounded-settlements")
    for index in range(count):
        lease_id = budget.reserve(
            f"candidate-{index}", 0.0, lease_seconds=10_000_000, now=0.0
        )
        budget.settle(lease_id, now=0.0)
        assert budget._expiry_heap == []
        assert budget._expiry_positions == {}
    assert budget.expiration_index_visits == 0
    assert budget.evaluations == count


def test_indexed_expiry_matches_deadlines_after_mixed_removal_and_renewal():
    from random import Random

    rng = Random(71)
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="mixed-expiry")
    ids = [f"lease-{index:03d}" for index in range(200)]
    expected = {}
    for lease_id in ids:
        deadline = rng.randint(1000, 3000)
        budget.reserve(lease_id, 0.0, lease_id=lease_id, lease_seconds=deadline, now=0.0)
        expected[lease_id] = deadline
    for lease_id in ids:
        budget.start(lease_id, now=0.5)
    rng.shuffle(ids)
    for lease_id in ids[:100]:
        budget.settle(lease_id, now=1.0)
        del expected[lease_id]
    for lease_id in ids[100:]:
        duration = rng.randint(1, 5000)
        budget.checkpoint(lease_id, "b" * 64, now=1.0)
        budget.resume(lease_id, lease_seconds=duration, now=1.0)
        expected[lease_id] = 1.0 + duration
    assert len(budget._expiry_heap) == len(budget._expiry_positions) == len(expected)
    assert dict((lease_id, deadline) for deadline, lease_id in budget._expiry_heap) == expected
    for at in (500.0, 1500.0, 3000.0, 6000.0):
        due = sorted(lease_id for lease_id, deadline in expected.items() if deadline <= at)
        assert budget.expire(now=at) == due
        for lease_id in due:
            del expected[lease_id]
        assert len(budget._expiry_heap) == len(budget._expiry_positions) == len(expected)
        assert budget._expiry_positions == {
            lease_id: index for index, (_, lease_id) in enumerate(budget._expiry_heap)
        }
    assert budget._expiry_heap == []


@pytest.mark.parametrize("invalid", [True, False, 1.5, [], {}])
def test_invalid_shard_seed_rejected_before_expiration_or_mutation(invalid, monkeypatch):
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="seed", clock=lambda: 0.0)
    budget.reserve("existing", 0.1, now=0.0, lease_seconds=1)
    before = budget.snapshot()
    def unexpected_expiration(**kwargs):
        pytest.fail("invalid seed reached expiration/state mutation")
    monkeypatch.setattr(budget, "_expire_due", unexpected_expiration)
    with pytest.raises(compute_budget_module.ComputeBudgetError, match="shard_seed"):
        budget.reserve("candidate", 0.1, shard_seed=invalid, now=2.0)
    assert budget.snapshot() == before


@pytest.mark.parametrize("seed", [None, 0, -1, 42, "seed-1", ""])
def test_valid_shard_seed_lifecycle_snapshot_round_trip(seed):
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="seed", clock=lambda: 0.0)
    lease = budget.reserve("candidate", 0.1, shard_seed=seed, now=0.0)
    for mutate in [lambda: None,
                   lambda: budget.start(lease, now=0.0),
                   lambda: budget.checkpoint(lease, "a" * 64, now=0.0),
                   lambda: budget.resume(lease, now=0.0),
                   lambda: budget.settle(lease, compute_hours=0.1, now=0.0)]:
        mutate()
        snapshot = budget.snapshot()
        assert snapshot["leases"][0]["shard_seed"] == seed
        assert ComputeBudget.from_snapshot(
            snapshot, clock=lambda: 0.0, expected_clock_domain=budget.clock_domain,
        ).snapshot() == snapshot


@pytest.mark.parametrize("section", ["leases", "events"])
@pytest.mark.parametrize("invalid", [True, False])
def test_snapshot_rejects_boolean_shard_seed_in_each_record(section, invalid):
    budget = ComputeBudget(ComputeBudgetLimits(), budget_id="seed", clock=lambda: 0.0)
    budget.reserve("candidate", 0.1, shard_seed=1, now=0.0)
    snapshot = budget.snapshot()
    snapshot[section][0]["shard_seed"] = invalid
    with pytest.raises(compute_budget_module.ComputeBudgetSnapshotError, match="shard_seed"):
        validate_compute_budget_snapshot(snapshot)
