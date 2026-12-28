# Stopping policies (engineering preview, not yet wired)

`libreevolve/core/stopping_policy.py` adds typed stopping policies for long,
open-ended runs (#356). The module is stand-alone: `core/loop.py` and
`cli.py` do not call it yet, so no run behaves differently today.

## Policies

- `WallClockDeadline(seconds)`: stop once total elapsed run time, summed
  across resumed segments, reaches `seconds`.
- `TargetScore(threshold, direction, absolute_tolerance, relative_tolerance)`:
  stop once the best valid finite score attains the threshold. The tolerance
  is `max(absolute, relative * |threshold|)`, and the default absolute
  tolerance is `1e-9`. Scores are never compared for exact float equality.
- `ScopeTimeBudget(scope_kind, scope, seconds)`: stop once the time spent
  inside one `phase` or `island` reaches `seconds`. The decision names the
  scope, and the caller decides what that scope ending means.
- `AnyOf(rules)` and `AllOf(rules)` combine rules and can be nested.

Config mapping, in shorthand:

```yaml
stopping_policy:
  wall_clock_seconds: 3600
  target: {threshold: 0.95, direction: maximize, absolute_tolerance: 1e-6}
  scope_budgets:
    - {scope_kind: island, scope: "0", seconds: 600}
  combine: any        # or all
```

A missing, `null` or `{}` mapping means **off**. When it is off, the
controller never reads its clock, never stops and writes no record.

## Evaluation patience

`EvaluationPatience(patience, direction)` in `core/evaluation_patience.py` is
a standalone helper. Call `observe(score, valid=...)` once per completed
training evaluation; do not call it for prompt attempts or skipped evaluations.
The first valid finite score establishes the baseline. Later strict improvements
reset the count; ties, invalid results and nonfinite scores count against
patience. Results before the baseline do not count. The signal latches at the
configured positive integer boundary. `snapshot()` returns JSON-compatible
state and `restore(snapshot, patience, direction)` validates it and requires
matching settings. An enabled stopping controller can record the latched signal
with `record_external_stop(StopReason.STAGNATION_PATIENCE)`. Neither helper is
wired into the run loop yet.

## Clock and resume

All timing goes through an injected monotonic clock, and tests use
`ManualClock`. Elapsed time never decreases. `StoppingController.snapshot()`
returns a `libreevolve.stopping_policy_state.v1` record holding the elapsed
run and scope time, the best scores and any latched decision.
`StoppingController.restore()` continues that budget in the new segment
rather than restarting it. A restore fails closed when the policy differs or
the policy hash was tampered with.

## Stop records

A stop gives a `StopDecision`, written as a
`libreevolve.stopping_decision.v1` record. Its typed reasons are:

- `wall_clock_deadline`
- `target_reached`
- `scope_time_budget`
- `stagnation_patience`: reserved for the #355 stagnation signal. This module
  names it but never evaluates it. Report it with `record_external_stop()`.

These reasons are deliberately not added to the frozen
`budget_contract.STOP_REASONS`. Each record carries a `legacy_stop_reason`
(`max_runtime_seconds` or `completed`) for `runtime.stop_reason`, so no
#546 frozen format changes.

## Wiring follow-up

The wiring waits for the current owners of these files to land their work:
`core/loop.py` belongs to #705 and `cli.py` to #719.

1. **Config:** add an optional `stopping_policy` field that defaults to
   `None`. Keep it out of serialized config when it is `None`, so existing
   manifests stay byte-identical. Parse it with `parse_stopping_policy`.
2. **`loop.py`:**
   - Build the controller with `StoppingController(policy)` and call
     `start()` once at loop start.
   - After each admission, call `observe_score(score, valid=...)`.
   - Bracket phases and islands with `enter_scope()` and `exit_scope()`.
   - Call `check()` before each generation and before each evaluation
     dispatch.
   - On a decision, set `budget.stop_reason = decision.legacy_stop_reason`,
     write `decision.to_record()` as a new versioned record, and export the
     verified best artifacts as usual.
   - Cap evaluator timeouts with `remaining_seconds()`.
3. **Resume:** persist `snapshot()` next to the controller checkpoint and
   restore it with `StoppingController.restore(snapshot, policy)` before the
   resumed segment starts.
4. **`cli.py`:** add flags or a config key for the deadline and the target.
   When a runtime or target policy is set, relax `max_generations` behind an
   explicit profile flag.
5. **#355:** when stagnation patience fires, call
   `record_external_stop(StopReason.STAGNATION_PATIENCE)`.
