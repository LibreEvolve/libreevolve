# Circle acceptance and signed C3 conventions

This note interprets [ThetaEvolve v1, sections 4.1, A.1 and A.4](https://arxiv.org/html/2511.23473v1#A1.SS4) (CC BY 4.0). It is an independently written mathematical comparison, not an evaluator, certificate, experiment, or verification of reported scores. The broader source comparison is in [the adjacent note](../2511-23473-comparison/README.md).

## Circle packing

The paper describes maximizing the sum of radii of disjoint circles in a unit square. It reports a tolerant task with absolute tolerance ε = 10⁻⁶, while identifying the zero-tolerance problem as a separate strict task. Its authors report shrinking radii to convert tolerant solutions to strict ones; that report is not itself a certificate for another configuration. See [§4.1](https://arxiv.org/html/2511.23473v1#S4.SS1) and [§A.1](https://arxiv.org/html/2511.23473v1#A1.SS1).

For centers `(x_i, y_i)`, radii `r_i ≥ 0`, and pairwise distances `d_ij`, strict containment requires `r_i ≤ x_i ≤ 1-r_i` and `r_i ≤ y_i ≤ 1-r_i`; strict non-overlap requires `d_ij ≥ r_i+r_j` for every pair. A tolerant rule can accept a boundary excursion or overlap within ε, and so a tolerant pass alone cannot establish these strict inequalities. For example, two radii summing to `0.4` at distance `0.3999995` overlap by `0.0000005`: it is within ε but fails strict non-overlap. This is fictional arithmetic, not a result from a validator.

A proposed certificate for any particular shrink must identify the original and resulting coordinates and radii, arithmetic precision, and independently checked containment and pairwise inequalities for *every* circle and pair. It must also check nonnegative radii and state the resulting sum, since shrinking changes the objective. Rounding and boundary errors cannot be resolved by assuming that a tolerance pass or a fixed shrink automatically proves strict validity. The certificate is a proposed evidence requirement, not an implementation here.

## Signed C3 objective

[§A.4](https://arxiv.org/html/2511.23473v1#A1.SS4) compares the earlier reported convention with the paper's corrected convention. For `n` heights `h_i`, a specified sequence of discrete autoconvolution samples `c_k`, and nonzero `S = sum(h_i)`, the two quantities are

- earlier: `abs(2n * max_k(c_k) / S²)`;
- corrected: `2n * max_k(abs(c_k)) / S²`.

Both are minimized. The absolute value is outside the maximum in the earlier expression and inside it in the corrected expression. The corrected value is at least the earlier value for the same samples and nonzero denominator; equality is not guaranteed. For a fictional arithmetic example, let `n = 2`, `S = 2`, and the sampled convolution values be `[-3, 1]`. The earlier expression is `1`, while the corrected expression is `3`. This illustrates the distinction without asserting that these arbitrary numbers arise from a particular height sequence or constitute a benchmark. A zero sum leaves both expressions undefined. Actual comparisons also need the same heights, sampling indices, discretization, evaluator version and numerical conventions; a matching task name is insufficient.

The paper states that its corrected scores and earlier reported scores are not directly comparable. Its claims and its reported conversion remain author reports, not independently reproduced outcomes. No optimizer, candidate, validator or model was run for this note.
