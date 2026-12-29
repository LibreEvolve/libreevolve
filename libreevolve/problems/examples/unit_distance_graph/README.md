# Unit-distance graph (engineering preview)

This toy benchmark uses finite graphs inspired by the Hadwiger–Nelson problem.
Scaffold the task and verify its bundled Moser spindle offline:

```sh
libreevolve init --problem unit_distance_graph ./unit-task
libreevolve benchmark verify unit_distance_graph --json
libreevolve benchmark verify unit_distance_graph --candidate ./unit-task/initial_programs/seed.py --json
```

`solve(4)` returns the points, edges and requested lower bound described in
[the task](task_description.txt). In the seed, each pair of triangles sharing
an edge forces the two opposite tips to have the same color in any three-coloring.
The two pairs share one tip, and the remaining tips are adjacent. This rules out
three colors on the seven vertices.

The evaluator and reference verifier both check the supplied edges, not an
induced graph. Decimal coordinates (shortest decimal representation for floats)
are compared as exact rationals. Inputs are limited to 128 characters, 100
significant digits and decimal exponents from -100 to 100. The tolerances apply
to finite coordinates, not an exact algebraic embedding or a theorem about the
chromatic number of the plane.

Bounded DSATUR must disprove a coloring with one fewer color than requested.
Only a proved `chromatic_lower_bound` of at least four earns a score. Unlike
the standalone `verify_graph` ratio `k/n`, the benchmark uses `k + 1/n` so a
higher bound always wins and extra vertices break ties against a construction.
The seed scores `4 + 1/7`. Both paths use one public case, no held-out data.
Candidate execution uses local subprocesses, not a security sandbox.
