# Weighted MAX-CUT gadgets (engineering preview)

Construct weighted two-label MAX-CUT gadgets for the fixed constraint `x != y`.
The public cases allow two and four auxiliary vertices. The bundled seed uses
unit-weight odd paths with three and five edges.

```bash
libreevolve init --problem tcs_max_k_cut ./max-cut-task
libreevolve benchmark verify tcs_max_k_cut
```

The verifier enumerates every labeling and requires `completeness > soundness`
for both cases, using exact rational weights. The score is the smaller of the
two gaps divided by their respective total edge weights, so multiplying every
weight by a constant does not improve the score. Receipts report exact per-case
values and pin the verifier source. This is a small public construction control,
not a held-out test or a new hardness result. Local candidate subprocesses are
not a security sandbox.
