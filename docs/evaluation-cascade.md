# Evaluation cascade and exit reasons

`CascadeEvaluator` in `libreevolve/core/evaluator.py` checks each candidate
in stages, cheapest first. Configured stages run as local subprocesses, which
are not a security sandbox.

## Stage order

1. `diff`: the proposed edit must apply. Edit errors exit here.
2. `syntax`: every Python file must parse.
3. With `strict_untrusted`, the execution boundary refuses before any
   validator runs (see [safety](safety.md)).
4. Configured `eval_stages`, in the order declared. When every stage declares
   `difficulty_or_scale`, the `level` values must strictly increase, so
   cheaper stages run first. Without configured stages, one `validate` stage
   runs.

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
