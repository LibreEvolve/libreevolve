# Low-discrepancy sequences (engineering preview)

Implement `solve(n)` to return an ordered sequence of `n` points in `[0, 1)^2`.
The evaluator calls `solve(64)` once and measures the first 16, 32, and 64
points of that same sequence. Return a plain list or tuple of `(x, y)` pairs;
coordinates may be plain integers, finite floats, or `fractions.Fraction`
values. Floats are converted to their exact binary rational values. Repeated
points count with multiplicity.

The primary metric, `negative_star_discrepancy`, is the negative arithmetic
mean of the three prefix discrepancies. Higher is better. The evaluator
computes each discrepancy on the exact critical-coordinate grid and rounds
only the reported numbers. Diagnostics report each prefix and compare it
against the corresponding Halton prefix (van der Corput coordinates in bases
2 and 3, starting at index 1). Beating Halton is not required for validity.
The seed clusters its points near the origin to leave room for improvement.

For offline scaffolding, select `low_discrepancy_seq` with `libreevolve init
--problem`. For the seed-only run pattern, see the [engineering-preview
quickstart](../../../../docs/alpha-quickstart.md#3-exercise-the-seed-only-path).
The three prefixes are public scoring cases, not held-out evidence. This
example does not establish optimality or live optimization performance.
Running candidate code locally is not a security sandbox.
