# Compute-budget configuration

Engineering preview, **configuration only, not wired into runs.**
`Config.compute_budget` is
validated and normalized, but no part of a run reads it yet: `evolve()`,
the evaluator and the manifest writer ignore it, and run limits still come
from `RunBudget`. Setting it has no effect on what a run spends. See
[compute budget](compute-budget.md) for the primitives it is meant to
configure.

## Shape

An absent block (`compute_budget: null`, the default) keeps the legacy path.
An explicit disabled block stays visible as `enabled: false` with every limit
`null`. An enabled block normalizes to this complete shape:

```yaml
compute_budget:
  enabled: true
  budget_id: run-42
  reservation_compute_hours: 0.001
  reservation_lease_seconds: 3600
  resources:
    cpu_cores: 1.0
    memory_gib: 0.0
    gpu_count: 0.0
  limits:
    max_compute_hours: null
    max_candidate_compute_hours: null
    max_worker_leases: 1
    max_cpu_cores: null
    max_memory_gib: null
    max_gpu_count: null
    max_provider_attempts: null
    max_tokens: null
    max_cost_microusd: null
  checkpoint_policy:
    every_operation: true
    retention: latest_and_event_stream
```

## Rules

`libreevolve.core.compute_budget_config.normalize_compute_budget_config()`
(schema name `libreevolve.compute_budget_config.v1`) applies these rules and
raises `ComputeBudgetConfigError`:

- `enabled` is required and must be a bool.
- Omitted fields take the defaults above.
- Unknown keys are rejected at every level.
- Numbers must be finite, and booleans are not accepted as numbers.
  `reservation_compute_hours` and `reservation_lease_seconds` must be
  positive; resources and limits must be non-negative.
- `max_worker_leases`, `max_provider_attempts`, `max_tokens` and
  `max_cost_microusd` are integers; the other limits are floats.
- `budget_id` must match `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}`. When omitted it
  defaults to the config's `run_id`, so the identity is run-scoped.
- When `enabled` is false, every limit must be `null`; an active limit is
  rejected rather than ignored.
- An enabled block must keep `checkpoint_policy.every_operation: true`, and
  `retention` must be `latest_and_event_stream`.

The normalizer returns new plain mappings and does not alias caller-owned
dictionaries.

## Identity

`Config.compute_budget_config_sha256()` returns the SHA-256 of the canonical
JSON of the normalized block (sorted keys, compact separators, ASCII, no NaN
or infinity). An absent block hashes the JSON value `null`. Nothing records
this digest in a run manifest yet.

`max_tokens` and `max_cost_microusd` here are compute-budget fields. They are
separate from the run-level `max_llm_tokens` and `max_llm_cost_microusd`,
which engineering-preview configs refuse.
