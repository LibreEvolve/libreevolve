# Mutually orthogonal Latin squares (engineering preview)

Scaffold the public task and run its offline preflight with
`libreevolve init --problem latin_squares_mols ./mols-task`.
To score the bundled seed offline from a source checkout, run
`python -m pytest tests/problems/test_latin_squares_mols.py --tb=short`.
Candidate code executes locally, not in a security sandbox.

`solve(n, k)` must return exactly `k` Latin squares of order `n` as nested
lists of Python integers. Unlike the standalone verifier, this task requires
the alphabet `0..n-1`. Every row and column must be a permutation. A failure
on any public case makes the whole submission invalid.

The seed constructs three orthogonal squares over GF(4), four modulo 5 and
six modulo 7. At order 10 the target is two orthogonal squares. The seed's
slopes 1 and 3 yield Latin squares but only 50 distinct ordered pairs in 100
cells. This leaves room to improve without sacrificing the other orders.

`pair_coverage` averages the distinct ordered-pair fraction over all pairs
of squares within each order, then over the four orders (seed: 0.875).
`is_valid` means the shapes, symbols and Latin conditions passed, not that
orthogonality was achieved. `exact_mols` requires every integer pair count
to reach `n*n` (seed: 0). These are fixed public cases, not held-out results.
