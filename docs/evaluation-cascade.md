# Evaluation cascade and exit reasons

`CascadeEvaluator` in `libreevolve/core/evaluator.py` checks each candidate
in stages, cheapest first. Configured stages run as local subprocesses, which
are not a security sandbox.

## Stage order

1. `diff`: the proposed edit must apply. Edit errors exit here.
2. `syntax`: every Python file must parse.
3. With `strict_untrusted`, the execution boundary refuses before any
   validator runs (see [safety](safety.md)).
4. Configured `eval_stages`. They run in the order declared, unless a stage
   declares `depends_on` (see
   [stage dependency graphs](#stage-dependency-graphs)). When every stage
   declares `difficulty_or_scale`, the `level` values must strictly increase
   in the order the stages actually run, so cheaper stages run first. Without
   configured stages, one `validate` stage runs.

A configured stage promotes only when all of these hold:

- the stage result is valid;
- the fitness is at or above `min_score` (a score exactly equal to the
  threshold promotes);
- every `metric_thresholds` and artifact or output check passes;
- any `hypothesis_test` passes;
- any `gate_policy` statistical gate returns `promote`.

The first stage that fails stops the cascade, so later stages never run.
Validity is checked separately from fitness: an invalid result never
promotes, whatever its score.

## Stage dependency graphs

A stage may list the stages it waits for in `depends_on`:

```yaml
eval_stages:
  - {name: smoke, depends_on: []}
  - {name: gate, depends_on: [smoke], min_score: 0.5}
  - {name: side, depends_on: [smoke]}
  - {name: final, depends_on: [gate, side]}
```

- **Default dependency.** A stage without `depends_on` waits for the stage
  declared just before it, and the first stage waits for nothing.
  `depends_on: []` makes a stage a root.
- **Linear lists are unchanged.** When no stage declares `depends_on`, the
  stages form the linear cascade above. Results, exit reasons and budget use
  are unchanged, and no `stage_schedule` record is written.
- **Validated at load.** The graph is checked when the configuration loads
  and again when the evaluator is built. A self-loop, an unknown dependency
  (including the built-in `diff`, `syntax` and `validate` stages), a
  duplicate name, a malformed list or a cycle is rejected with a typed
  `StageGraphError`. It is a `ConfigError`, and no evaluation starts.
- **Execution order.** Stages run one at a time. A stage is ready once every
  dependency has promoted, and among ready stages the one declared first runs
  first. The example runs `smoke`, `gate`, `side`, `final`, whatever order
  the stages are declared in.
- **Difficulty levels.** The `difficulty_or_scale.level` rule is checked in
  that execution order. So each stage needs a higher level than its
  dependencies, and two independent stages cannot share a level. Levels
  `smoke=1, gate=2, side=3, final=4` are accepted in any declaration order.
  Levels that increase only in declaration order but not in execution order
  are rejected with `StageGraphLevelOrderError`.
- **Early pruning.** Every stage must promote for the candidate to be valid,
  so the first failing stage settles the result, exactly as in the linear
  cascade. Every stage that has not started is then skipped without running
  and never requests resource budget. A skipped stage is recorded as one of:
  - `upstream_failed`: it is downstream of the failure;
  - `candidate_rejected`: it was independent but still pending.
- **Telemetry.** `metadata["stage_schedule"]` (schema `stage_schedule_v1`)
  records, for each stage, `wait_sec`, `queue_depth`, `status` and the prune
  reason. It also records `early_pruned_count`, `upstream_pruned_count`,
  `speculative_pruned_count` and `max_queue_depth`.

Stages of one candidate are scheduled in one process. A running stage is not
interrupted. The search loop does not overlap stages across candidates. A
standalone `StagePipelineCoordinator` can overlap caller-supplied fast and
heavy callables, with ordered release and bounded outstanding candidates; its
heavy callable can use `StageScheduler`. It does not reserve evaluator budgets
or dispatch work in the search loop. Closing an abandoned iterator cancels
queued work and waits for already-running callables to finish.

## Evaluator work limits

`max_evaluations` is checked before each evaluation starts, so it bounds how
many evaluations run.

The other run-wide evaluator limits are **soft**:

- `max_evaluator_seconds`
- `max_evaluator_subprocess_attempts`
- `max_evaluator_stage_samples`
- `max_evaluator_retry_attempts`
- `max_evaluator_timeouts`
- `max_evaluator_sample_budget_exhaustions`
- `max_evaluator_stage_budget_exhaustions`

The loop adds an evaluation's work to these counters after the evaluation
finishes, and stops before the next evaluation once a limit is reached. It
does not reserve work before each subprocess.

This means an evaluation that starts under a limit runs its whole cascade.
For example, with `max_evaluator_subprocess_attempts: 2` and four configured
stages, one seed evaluation launches and records all four validator
subprocesses. The run then stops with that `stop_reason`. The recorded
`consumed` counters match the physical launches.

`libreevolve run` prints a note when any of these limits is set.

There is a hard per-subprocess cap, but only through the Python API:
`CascadeEvaluator(..., resource_budget=EvaluatorResourceBudget(EvaluatorResourceCaps(max_attempts=N)))`.
It refuses each attempt before spawning it, which ends the cascade with
`resource_budget_exhausted`. The search loop behind `libreevolve run` does
not configure one today.

## Exit reasons

`EvaluationResult.error` and each stage's `stop_reason` keep the detailed
code. `metadata["cascade_exit"]` (schema `cascade_exit_v1`) and each
`configured_stage_results[*].exit_reason` record one stable category:

| Category | Detailed codes |
| --- | --- |
| `passed` | none; the result is valid and has no error code |
| `below_threshold` | `stage_threshold_not_met` |
| `gate_rejected` | `statistical_gate_rejected`, `hypothesis_test_not_met` |
| `invalid` | `domain_invalid`, `sample_invalid`, `constraint_violation`, `malformed_metrics`, `syntax_error`, `materialization_error`, edit errors such as `search_not_found` |
| `timeout` | `timeout` |
| `budget_exhausted` | `stage_budget_exhausted`, `sample_budget_exhausted`, `resource_budget_exhausted` |
| `boundary_refused` | `untrusted_boundary_refused` |
| `integrity_violation` | `runner_tamper`, `held_out_isolation_violation`, `anti_cheat_*_violation` |
| `error` | `subprocess_error`, and any code not listed above |

An unknown code maps to `error` and never to `passed`. The `cascade_exit`
record also names the exit `stage`, the `configured_stage_index` where a
configured stage rejected, and the `promoted_stages`.

These categories describe one evaluation. The search loop's admission gate
and archive retention are separate decisions (see
[reading saved results](results.md)).
