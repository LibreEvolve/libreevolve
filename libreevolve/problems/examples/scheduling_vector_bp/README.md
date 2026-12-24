# Two-resource scheduling vector bin packing (engineering preview)

A deterministic, seeded simulator for online multi-resource placement, inspired
by the cluster-scheduling heuristic search described in AlphaEvolve
(arXiv:2506.13131, section 3.2). Every workload is synthetic: traces are drawn
from fixed seeds with local `random.Random` instances. No real, proprietary or
sanitized production cluster trace is used, and no published result is
reproduced or claimed.

Candidate interface:
`choose_machine(demand: tuple[int, int], free: list[tuple[int, int]], capacity: list[tuple[int, int]]) -> int`.
The simulator calls it only when some machine has room, and the returned
machine must have room for both CPU and memory. Any infeasible placement
(out-of-range or non-`int` index, a machine without room, or an exception)
makes the whole evaluation invalid with zero placeholders for every metric.
Tasks that fit no machine are recorded as unplaced. The seed is first fit.

Simulation: tasks arrive in time order and leave after their duration;
departures at a time are applied before arrivals at that time. After every
arrival, a machine whose free vector cannot hold the case's probe shape (the
lower-median task CPU and lower-median task memory) strands all its free CPU and
memory. Totals are exact integers and `Fraction`s until the final conversion:

- `stranded_cpu_fraction`, `stranded_mem_fraction`: stranded units divided by
  capacity units summed over every snapshot.
- `unplaced_fraction`: unplaced tasks divided by all tasks.
- `quality` (primary): `(1 - unplaced) * (1 - (stranded_cpu + stranded_mem) / 2)`.

Coordinator interface: `evaluate(code)` scores the training corpus (three
handcrafted edge cases plus six seeded 360-task traces on three fleets).
`evaluate_holdout(code)` scores four traces with different seeds, fleets, class
mixes and durations; it is reporting-only and must not feed prompts, selection
or stopping decisions. These public fixtures are not a secret test set.
`simulate`, `score`, `generate_case` and `check_case` are exposed for tests.

The engine runs validators in a temporary local subprocess with a timeout;
direct calls run candidate Python in the caller. Neither is a security sandbox.
The balance-aware heuristic in the tests calibrates that the score separates
policies; it is not discovery evidence.
