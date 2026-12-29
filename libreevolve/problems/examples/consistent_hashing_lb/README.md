# Bounded-load shard routing (engineering preview)

Improve `assign_shard(key_id, node_states, rng_seed)` in `initial_programs/seed.py`.
The seed places eight virtual points per node on a consistent ring. Starting
from the key's stable 64-bit position, it walks clockwise past nodes already
at half capacity to leave room for hot keys. This soft limit is a heuristic;
the simulator enforces the actual hard limit after every assignment.

```sh
libreevolve init --problem consistent_hashing_lb ./routing-task
libreevolve benchmark verify consistent_hashing_lb
```

## Public scoring

Each of three deterministic Zipf traces (skews 0.6, 0.9 and 1.1) draws
1,024 requests over 64 keys. Replay each trace first on four nodes, then
after adding a fifth, then after removing an original node. Loads reset on
replay. Route each distinct key once, in first-appearance order, with all its
requests. The policy sees a fresh list of node dictionaries (`id`, `load`,
`capacity`) and a seed fixed per trace and key. It must return an active
integer node ID. A missing node, non-integer ID, callback error or load above
512 requests invalidates the candidate; partial traces earn no credit.

- `p99_load_imbalance`: for each replay divide each node's utilization by
  cluster utilization. Pool the 13 ratios per trace and take the nearest-rank
  99th percentile (the maximum for this small cluster).
- `remapping_churn_fraction`: fraction of distinct keys that change node,
  counting each key once per transition, not once per request.
- `routing_score`: maximize `1 / (mean_imbalance + mean_churn)`. Both costs
  are averaged equally over traces. Transitions never cross trace boundaries.

Search runs the callback directly. For CLI verification keep the `solve(case)`
adapter: it returns node IDs in membership order and then key order. The
verifier replays these assignments and recomputes loads and score. It requires
a valid, positive score, not improvement over the seed. A CLI receipt checks
public assignments, not that a particular algorithm produced them.

## Reporting after search

Call `held_out.validate_holdout.evaluate_holdout(assign_shard)` explicitly
from the bundled example package to measure generalization to new seeds and
Zipf skews. These repository fixtures are public, but excluded from training,
prompts, scaffolds and CLI reference bundles. Do not use them for selection
or stopping. This toy simulation measures no network or production performance.
Local execution of candidate code is not a security sandbox.
