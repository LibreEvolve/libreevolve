# Compute budget

Engineering preview, **not wired into runs.**
`libreevolve.core.compute_budget` holds in-memory accounting primitives for
expensive evaluation work. A normal `libreevolve run` does not construct
them: the run's limits come from `RunBudget` in `libreevolve/core/budget.py`.
The primitives start no workers, launch no evaluators and write no files.

## `ComputeBudget`

`ComputeBudget(limits, *, budget_id="default", clock=None,
clock_domain=None)` is a versioned state machine (schema
`libreevolve.compute_budget.v1`) for reservations, worker leases,
settlement and resumable snapshots.

`ComputeBudgetLimits` can bound `max_compute_hours`,
`max_candidate_compute_hours`, `max_worker_leases`, `max_cpu_cores`,
`max_memory_gib`, `max_gpu_count`, `max_provider_attempts`, `max_tokens` and
`max_cost_microusd`. `ResourceRequest` describes CPU, memory and GPU needs;
`Spend` describes provider attempts, tokens and micro-USD cost.

A reservation counts consumed usage plus every unreconciled reservation, so
concurrent leases cannot spend the same capacity twice. Lease lifecycle:

```text
queued -> running -> checkpointed -> running
   |         |           |
   +---------+-----------+--> completed | failed | cancelled
                    expired --> reconciled
```

| Method | Effect |
|---|---|
| `reserve(candidate_id, compute_hours, ...)` | Creates a queued lease, or raises `ComputeBudgetLimitExceeded` |
| `start(lease_id)` | queued to running |
| `checkpoint(lease_id, checkpoint_id)` | running to checkpointed |
| `resume(lease_id)` | checkpointed to running |
| `expire()` | Marks overdue leases expired; their reservations stay held |
| `settle(lease_id, status=..., compute_hours=..., spend=...)` | Records actual usage, even above the reservation |
| `reconcile(lease_id, ...)` | The only way to release an expired lease |
| `snapshot()` / `from_snapshot(...)` | Strict versioned handoff and restore |

Settlement records actual usage even when it exceeds a limit, because the work
has already happened; later reservations then fail closed. An expired lease
keeps its reservation because the worker may still be running or may have
incurred unknown cost. A rejected mutation leaves leases, events and totals
unchanged. Errors derive from `ComputeBudgetError`
(`ComputeBudgetLimitExceeded`, `ComputeBudgetStateError`,
`ComputeBudgetSnapshotError`).

```python
from libreevolve.core.compute_budget import ComputeBudget, ComputeBudgetLimits, Spend

budget = ComputeBudget(ComputeBudgetLimits(max_compute_hours=8), budget_id="run-42")
lease = budget.reserve("candidate-a", 0.25, spend=Spend(provider_attempts=1))
budget.start(lease)
budget.settle(lease, compute_hours=0.20, spend=Spend(provider_attempts=1))
restored = ComputeBudget.from_snapshot(budget.snapshot(), expected_budget_id="run-42")
```

## `EvaluatorResourceBudget`

`EvaluatorResourceBudget(caps, *, budget_id="evaluator", ...)` adapts a
`ComputeBudget` for the evaluator. Before each evaluator subprocess,
`allocate(stage_name=..., requested_elapsed_sec=...)` grants or refuses the
attempt, and `settle(...)` records one accounting record per attempt.
`CascadeEvaluator` accepts it as `resource_budget=`, and a refusal fails the
candidate as `resource_budget_exhausted`. Only Python callers can supply one:
`evolve()` does not pass a `resource_budget`, and no config key or CLI flag
selects it. This matches the
[evaluation cascade](evaluation-cascade.md) page.

## Boundaries

A reservation is accounting, not isolation: it is not a security sandbox or a
cross-host scheduler. Token and cost fields are arithmetic over values a
caller supplies. They do not measure subscription charges, which may remain
unknown. See [compute-budget configuration](compute-budget-config.md) for
the config block that will select these primitives once they are wired.
