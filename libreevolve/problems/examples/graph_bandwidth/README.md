# Sparse graph ordering (engineering preview)

Scaffold the training task offline with `libreevolve init --problem graph_bandwidth layout`.
The seed returns the identity order. Replace `order_vertices(n, edges)` with a
heuristic that returns a plain list of integer vertex IDs in order. A missing,
repeated or out-of-range ID, a boolean, or a non-list result invalidates the
entire candidate. Each call gets a fresh edge list of undirected pairs.

Training uses a 4×4 grid, a complete binary tree, a four-dimensional hypercube
and a sparse random graph with twice as many edges as vertices. Vertex labels
are shuffled deterministically. `bandwidth` sums the maximum edge length of
each graph; `profile` sums the distance from each vertex to its earliest
preceding neighbor (zero if absent). Both are exact integer totals to minimize.

`quality` averages eight ratios, one per graph and cost: `baseline / (baseline + cost)`.
Larger is better, with 0.5 for matching Cuthill–McKee throughout. The standalone
validator pins the baseline pairs; offline tests recompute them with the
package's deterministic `graph_layout` scorer. This is a synthetic exercise,
not a claim of optimality or performance on production matrices.

After search, report once on a frozen, trusted candidate with the original
package, not the scaffold. The distinct graph parameters and reference pairs
in `held_out/` are omitted by `init` and never used for training or stopping.

```python
from pathlib import Path
from libreevolve.problems.examples.graph_bandwidth.validate import evaluate_holdout

code = Path("layout/initial_programs/seed.py").read_text(encoding="utf-8")
print(evaluate_holdout(code))
```

Direct calls execute candidate code in the caller. Local subprocess evaluation
is not a security sandbox.
