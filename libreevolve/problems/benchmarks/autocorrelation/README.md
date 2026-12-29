# Autocorrelation inequality benchmark

This problem searches over rational heights of an equal-width step function on
`[-1/4, 1/4]`. Its integral is one, so with `n` intervals the heights sum to
`2n`. The self-convolution is a piecewise-linear function on `[-1/2, 1/2]`.
The evaluator uses the exact knots in `knots.py` and retains rational values
until it reports the objective as a finite number.

The seed's `mode()` selects one objective and `heights()` returns its finite
sequence of integer or rational-string values:

- **C1:** minimize the supremum of the nonnegative self-convolution.
- **C2:** maximize the integral of the squared self-convolution.
- **C3:** signed mode; minimize the integral of the absolute value of the
  self-convolution. Negative heights are allowed only in this mode.

The evaluator exposes one maximize-direction score: `-sup_abs` for C1,
`integral_square` for C2, and `-integral_abs` for C3. Heights must be rational,
the interval count must be from 1 through 4096, and normalization is exact.
C1 and C2 reject negative heights. Malformed, non-normalized, or degenerate
candidates are rejected before scoring. Scores are recomputed from the
candidate and are not paper-reported outcomes.

The seed is the uniform density on the interval. A nonuniform C2 candidate can
improve its squared-integral objective while keeping the same support and
normalization constraints. The direct exact coefficient convolution is
quadratic in the interval count, so 4096 is a practical input ceiling rather
than a claim of asymptotic efficiency.
