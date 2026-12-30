# Cluster scheduling placement benchmark

This loadable source-tree benchmark evolves a small Python placement heuristic. `initial_programs/seed.py` defines `score(task, placement)`. The validator enumerates every feasible machine and commits the highest scoring placement, so a policy cannot improve its result by declining work. Invalid callback values or exceptions invalidate evaluation.

Run offline from the repository root:

```python
from pathlib import Path
from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks.cluster_scheduling import validate

problem = load_problem(Path("libreevolve/problems/benchmarks/cluster_scheduling"))
result = validate.evaluate(problem.initial_programs[0])
print(result)
print(validate.evaluate_diagnostics(problem.initial_programs[0])["p95_scheduling_latency_us"])
```

The validator owns machine state, arrivals, departures, feasibility, placements and metrics. Training traces are deterministic synthetic workloads generated from local random generators. CPU, RAM and GPU are abstract integer units; machine labels are available to policies, but no generated training or evaluation task has an affinity requirement; priority breaks arrival ties, and the probe vector defines stranded capacity. No production trace is embedded or inferred.

`quality` is maximized and equals `(1 - failed placement fraction) * (1 - stranded_capacity_pct / 100)`. `failed_placements` and stranded capacity are minimized. The worst per-trace p95 scheduling latency is a diagnostic, available through `evaluate_diagnostics(code)` on the training traces or `evaluate_evaluation(code)` on the evaluation traces. Each trace uses the nearest-rank p95 of wall-clock time spent scanning all machines per arrival, including arrivals with no feasible machine or callbacks. Latency is excluded from search evaluator output, fitness, selection scores and archive objective vectors; fitness is repeatable for a policy regardless of timing. `evaluate_evaluation(code)` uses independent deterministic traces for explicit post-search reporting. Those traces stay within the validator, never enter candidate workspaces or prompts, and never influence search fitness or stopping decisions.

This small synthetic model omits real cluster dynamics, networking, preemption and operational constraints. It is an engineering preview benchmark, not a production comparison or security sandbox. Candidate Python runs locally with the evaluator's privileges.
