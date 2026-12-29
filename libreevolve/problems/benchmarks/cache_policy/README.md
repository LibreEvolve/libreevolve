# Cache-policy simulation

This engineering-preview utility evaluates trusted Python replacement policies
on synthetic set-associative cache traces. It does not register a runnable
LibreEvolve benchmark or measure hardware performance.

- Use `holdout_eval.evaluate_development(policy_factory)` when developing a
  policy, and `holdout_eval.evaluate_holdout(policy_factory)` to check a fixed
  policy. Do not use holdout results in tuning or stopping decisions. Both
  splits are reproducible fixtures; they are not secret datasets.
- Each split has a one-pass stream, a repeating conflict cycle longer than the
  set's associativity, and a Zipfian popularity trace (sampling weights `1/rank`).
  The two splits use disjoint cache-line addresses and different trace sizes and
  seeds. The evaluator requests a new policy instance and starts a cold cache
  for every trace. Pass `simulator.LRU` as the factory to reproduce the baseline.
- Each trace reports candidate and LRU hits, misses, evictions and hit rate. The
  suite score is total LRU misses divided by total candidate misses on the same
  traces. LRU scores `1.0`; higher scores mean fewer simulated misses. This is not
  IPC or a geometric mean across workloads.
- The model uses four sets, four ways per set and 64-byte lines. Each stored
  policy metadata value must fit in eight unsigned bits. The simulator examines
  only the current set, but it does not verify the Python policy's own storage,
  runtime or side effects. The budget applies only to metadata returned to
  the simulator; this is not an isolation boundary.
