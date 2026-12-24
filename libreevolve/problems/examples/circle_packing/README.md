# Circle packing, n = 26 (engineering preview)

Pack 26 disjoint circles inside the unit square and maximize the sum of radii.
This is the circle packing problem from the AlphaEvolve mathematical results
(Novikov et al., "AlphaEvolve: A coding agent for scientific and algorithmic
discovery", 2025, arXiv:2506.13131, Appendix B).

Candidate interface: `solve(n: int = 26) -> list[tuple[float, float, float]]`,
returning 26 `(x, y, r)` triples. The cascade calls `solve(26)`.

The seed places equal circles of radius 0.08 in staggered rows of 5 and 6, with
a 1e-6 gap between neighbours. It is strictly valid and scores
`26 * 0.08 = 2.08`, deliberately far from the best known values.

## Verifier

`validate.py` is stdlib-only and deterministic:

- Every value converts exactly to a `fractions.Fraction`, so the checks involve
  no rounding and no square roots and give the same verdict on every platform.
- The one tolerance is `TOLERANCE = 2**-40` (about 9.09e-13), applied to every
  containment and separation inequality. Tests cover both sides of each edge.
  Shrinking every radius of an accepted packing by the tolerance yields a
  packing that is valid with no slack, so the tolerance inflates the score by
  less than `26 * 2**-40`.
- The score is recomputed from the returned radii. Nothing the candidate says
  about its own score is read.
- A rejection gives exactly one typed reason, returned in `outputs.reason`:
  `candidate_load_failed`, `missing_solve`, `candidate_raised`,
  `malformed_output`, `wrong_count`, `non_finite`, `non_positive_radius`,
  `out_of_bounds` or `overlap`. Invalid results score zero.

Entry points:

- `evaluate(code)` is the normal cascade validator. It runs under the engine's
  local validator subprocess and evaluator timeout (`timeout_sec`); a hanging
  `solve` ends with the evaluator's `timeout` error.
- `reference_cases(root)` and `reference_score(root, cases, outputs)` let the
  same file act as the verifier of a hash-pinned reference bundle
  (`libreevolve.core.reference_verifier`). The candidate then runs in its own
  `python -I` process and the verifier sees only its JSON outputs. Put only
  `validate.py` (for example as `verify.py`) in the bundle, never the seed;
  otherwise the candidate workspace would contain bundle bytes and be refused.

There are no held-out variants: n = 26 in the unit square is a single public
instance, so nothing here needs to be kept out of the workspace.

## Published reference values

The AlphaEvolve paper reports a sum of radii of 2.635 for n = 26, compared with
a previous best of 2.634 (arXiv:2506.13131, Appendix B). These numbers are
cited targets only. LibreEvolve makes no claim to have reached or reproduced
them.

## Boundary

Local subprocess execution is not a security sandbox. Direct `evaluate` calls
run candidate code in the caller's process.
