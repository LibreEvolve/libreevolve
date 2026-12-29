# Regular graph certificates (engineering preview)

Run the public seed offline with `libreevolve benchmark verify regular_graph_indset --json`.
To edit it, use `libreevolve init --problem regular_graph_indset my-graphs` and pass
`--candidate my-graphs/initial_programs/seed.py` to the verification command.
Local Python execution is not a security sandbox.

`solve(case)` returns adjacency lists and an integer `least_eigenvalue` L. The
validator checks simplicity, symmetry, degree, girth and every supplied witness.
It uses exact rational elimination to require that A − LI is both positive
semidefinite and singular. This restricts the task to graphs with an integer
least eigenvalue; the standalone Python API also accepts conservative rational
bounds, which are **not** sufficient here.

| Public case | Seed | Verified fraction f | Hoffman bound H | H − f | Score |
| --- | --- | --- | --- | --- | --- |
| 10 vertices, degree 3, girth ≥ 5 | Petersen graph | 2/5 (exact search) | 2/5 | 0 | 2/5 |
| 32 vertices, degree 4, girth ≥ 4 | Bipartite circulant | 8/32 (witness) | 1/2 | 1/4 | 1/5 |

The case score is `f / (1 + H - f)`, where `H = -L / (degree - L)`. A larger
verified fraction and a smaller margin improve the score. The seed mean is
3/10. The second witness deliberately leaves room for improvement. Its margin
is relative to the submitted set, not the unknown independence number. The
validator keeps exact fractions until converting the mean to a numeric metric.
A single malformed output rejects the submission. These two public cases are
an offline control, not evidence of generalization or optimality.
