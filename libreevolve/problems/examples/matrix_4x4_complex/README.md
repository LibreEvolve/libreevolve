# Matrix multiplication, 4x4 complex (engineering preview)

Find a bilinear algorithm that multiplies two 4x4 complex matrices with as
few scalar multiplications as possible, that is, a low-rank decomposition of
the `<4, 4, 4>` matrix-multiplication tensor over the complex numbers. This is
the AlphaEvolve section 3.1 headline task (Novikov et al., "AlphaEvolve: A
coding agent for scientific and algorithmic discovery", 2025,
arXiv:2506.13131).

| Scheme | Scalar multiplications |
| --- | --- |
| Standard algorithm (the seed) | 64 |
| Strassen's 2x2 scheme on 2x2 blocks (Strassen 1969) | 49 |
| AlphaEvolve, complex coefficients (cited) | 48 |

Candidate interface: `solve(n: int = 4) -> dict`, returning
`{"multiplications": R, "terms": [[u, v, w], ...]}` with exactly `R` terms
(1 to 64). Each factor has 16 coefficients over the row-major entries
`(x11, ..., x44)`. Term `r` computes `m_r = (u . vec(A)) * (v . vec(B))` and
adds `w[k] * m_r` to `vec(C)[k]`.

- `initial_programs/seed.py` is the standard 64-multiplication algorithm
  (score `1/64`).
- No better scheme is shipped in this directory. The offline tests build the
  49-multiplication Strassen-squared scheme from Strassen's published 2x2
  formulas to show the verifier accepts it.

## Verifier

`validate.py` is stdlib-only and deterministic, and uses no float tolerance:

- Coefficients are exact Gaussian rationals: a real is an `int`, an exact
  `fractions.Fraction` or a `"p"` / `"p/q"` string; a complex coefficient is a
  `[re, im]` pair of reals. Floats, bools, Python `complex` values and
  subclasses are refused. Each part satisfies `|x| <= 16` with denominator
  `<= 16`.
- Coefficients are scaled by the scheme's common denominator and every
  computation is on Gaussian integers. The scheme is run on deterministic
  public probe matrices, then the full 16x16x16 tensor
  `sum_r u_r (x) v_r (x) w_r` is rebuilt and compared exactly with the
  matrix-multiplication tensor; this covers every input.
- The declared `multiplications` must equal the number of terms, and a term
  with an all-zero factor is refused, so the count cannot be understated or
  padded. The score `inverse_rank = 1 / R` is recomputed; nothing else the
  candidate says about itself is read.
- `meets_target` is true only for a scheme that passed both exact checks with
  `R <= 48`, and `scheme_sha256` is the digest of its canonical exact form so
  the claim can be re-checked.
- A rejection gives exactly one typed reason in `outputs.reason`:
  `candidate_load_failed`, `missing_solve`, `candidate_raised`,
  `malformed_output`, `multiplication_count_mismatch`,
  `term_count_out_of_range`, `wrong_factor_length`, `non_exact_coefficient`,
  `coefficient_out_of_range`, `zero_factor`, `product_mismatch` or
  `tensor_mismatch`. Invalid results score zero.

Entry points: `evaluate(code)` is the cascade validator, and
`reference_cases(root)` / `reference_score(root, cases, outputs)` implement
the reference-bundle protocol (`libreevolve.core.reference_verifier`), so
`libreevolve benchmark verify matrix_4x4_complex` checks a candidate with the
verifier in its own hash-pinned bundle. Acceptance there requires a valid
scheme and `score >= 1/64` (at most the standard 64 multiplications); reaching
48 is reported through `meets_target`, not required.

## Boundary

LibreEvolve makes no claim to have found or reproduced a 48-multiplication
scheme. A valid scheme proves an upper bound on the rank over the Gaussian
rationals and nothing else. All probes are public; there are no held-out
cases. Local subprocess execution is not a security sandbox, and direct
`evaluate` calls run candidate code in the caller's process.
