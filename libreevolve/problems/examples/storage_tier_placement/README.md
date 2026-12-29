# Storage tier placement (engineering preview)

This offline toy models online placement, not compiler execution or real
hardware. The editable `initial_programs/seed.py` chooses the first tier with
room in arrival order. Its `select_tier` callback sees only the current
object, free bytes and synthetic tier specifications.

| Index | Tier | Capacity (bytes) | Latency (µs) | Physical/logical write factor |
| --- | --- | ---: | ---: | ---: |
| 0 | NVMe | 8 | 1 | 2.5 |
| 1 | SSD | 12 | 5 | 1.25 |
| 2 | HDD | 32 | 14 | 1 |

An arrival at tick `t` occupies its tier until just before arrivals at
`t + ttl`. Same-tick arrivals keep input order. There is no migration or
queueing. The simulator counts `(read_freq + write_freq) * ttl` operations
at the chosen latency and `size_bytes * write_freq * ttl` logical write
bytes. It uses nearest-rank p95 and divides total physical write bytes by
total logical write bytes (zero for no writes). Each trace has equal weight.
The primary `negative_cost` is minus the mean of p95 in µs plus the ratio
with a synthetic weight of 1 µs. The evaluator maps `[-16.5, 0]` to `[0, 1]`
for search. Any invalid placement invalidates the whole result.

`validate.evaluate(code)` runs only the three staggered training traces.
After search, call `validate.evaluate_holdout(code)` on a frozen candidate
for a separate report. Only this call loads `held_out/bursts.json`, where
simultaneous read and write bursts shift the arrival pattern. Rows are
`[tick, size_bytes, read_freq, write_freq, ttl]`. Never use these reports for
search, selection or stopping. The validator runs Python code, not a sandbox.

Run the focused offline checks from the repository root with
`python -m pytest tests/problems/test_storage_tier_benchmark.py --tb=short`.
