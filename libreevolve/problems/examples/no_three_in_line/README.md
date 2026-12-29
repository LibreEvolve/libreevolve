# No three in line (engineering preview)

`solve(n)` returns a list of pairs of integers in `range(n)`. The objective
is the total number of distinct points placed on the three public grids
(`n = 8, 12, 16`), with no three collinear on any one grid. Each row can
contain at most two points, so the total is bounded by 16 + 24 + 32 = 72.
This is an upper bound, not a claim about the seed's performance.

The deterministic seed visits shifted parabolas modulo `n` and skips any
point that would form a line with two accepted points. The verifier instead
reduces each direction from an anchor by its integer gcd and canonicalizes
its sign. Repeated directions identify collinear triples, even when the
anchor is between the other points. This takes O(k²) time and O(k) extra
space for k points on these bounded grids, with no floating-point tests.

A malformed point, duplicate, out-of-bounds coordinate or collinear triple
invalidates the whole construction and earns zero points. Empty placements
are valid but contribute nothing. CLI verification requires a positive total
and three valid placements; acceptance does not certify optimality.

Run `libreevolve benchmark verify no_three_in_line --json` to check the seed,
or `libreevolve init --problem no_three_in_line my-grid` to scaffold a task.
Both evaluation paths use the same public grids. There is no held-out result
or comparison to AlphaEvolve. Local subprocess execution is not a sandbox.
