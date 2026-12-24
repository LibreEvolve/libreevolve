# Matrix multiplication, 2x2 tensor decomposition (engineering preview)

Find a low-rank decomposition of the 2x2 by 2x2 matrix-multiplication tensor,
that is, a bilinear algorithm for `C = A @ B` that uses few scalar
multiplications. Tensor decomposition for matrix multiplication is one of the
AlphaEvolve mathematical tasks (Novikov et al., "AlphaEvolve: A coding agent
for scientific and algorithmic discovery", 2025, arXiv:2506.13131). This
example is the smallest instance, kept as an exactly checkable control.

Candidate interface: `solve(n: int = 2) -> list[list[list[int]]]`, returning
1 to 8 terms `[u, v, w]` of four coefficients each over the row-major entries
`(x11, x12, x21, x22)`. Term `r` computes
`m_r = (u . vec(A)) * (v . vec(B))` and adds `w[k] * m_r` to `vec(C)[k]`.

- `initial_programs/seed.py` is the naive rank-8 algorithm (score `1/8`).
- `benchmark_candidates/strassen_rank7.py` is Strassen's rank-7 algorithm
  (V. Strassen, "Gaussian elimination is not optimal", Numerische Mathematik
  13, 354-356, 1969), kept as a known-good control. It is not part of the
  search and not a LibreEvolve result.
- `fixtures/smoke_cases.json` and `fixtures/main_cases.json` are public
  integer `(A, B)` pairs.

## Verifier

`validate.py` is stdlib-only and deterministic, and uses no float tolerance:

- Coefficients must be exact: `int`, `fractions.Fraction`, or a `"p"` /
  `"p/q"` string (the exact form JSON can carry). Floats, bools and subclasses
  are refused. `|c| <= 16`, denominators `<= 16`, at most 8 terms, exactly
  4 coefficients per factor.
- The algorithm is run in rational arithmetic on every fixture case and
  compared with the naive product. Then the full 4x4x4 tensor
  `sum_r u_r (x) v_r (x) w_r` is rebuilt and compared exactly with the
  matrix-multiplication tensor; this covers every input, not only the
  fixtures.
- The rank (terms whose three factors are all non-zero) and the score
  `inverse_rank = 1 / rank` are recomputed. Nothing the candidate says about
  itself is read.
- A rejection gives exactly one typed reason in `outputs.reason`:
  `candidate_load_failed`, `missing_solve`, `candidate_raised`,
  `malformed_output`, `term_count_out_of_range`, `wrong_factor_length`,
  `non_exact_coefficient`, `coefficient_out_of_range`,
  `fixtures_unavailable`, `fixture_mismatch` or `tensor_mismatch`. Invalid
  results score zero.

Entry points:

- `evaluate(code)` is the normal cascade validator, run under the engine's
  local validator subprocess and evaluator timeout. It reads the fixtures next
  to `validate.py`.
- `reference_cases(root)` and `reference_score(root, cases, outputs)` let the
  same file act as the verifier of a hash-pinned reference bundle
  (`libreevolve.core.reference_verifier`). Put `validate.py` (for example as
  `verify.py`) and `fixtures/*.json` in the bundle, never the seed or the
  Strassen control; the candidate then runs in its own `python -I` process
  and its JSON output is checked against the bundle's fixtures.

All fixtures are public. There are no held-out cases, so nothing here needs
to be kept out of the workspace.

## Published reference values

Strassen (1969) showed that 2x2 matrices can be multiplied with 7 scalar
multiplications instead of 8. AlphaEvolve reports results on larger
matrix-multiplication tensors (arXiv:2506.13131). These are cited results
only; LibreEvolve makes no claim to have discovered or reproduced any of them.

## Boundary

Local subprocess execution is not a security sandbox. Direct `evaluate` calls
run candidate code in the caller's process.
