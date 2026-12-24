# embedded_evaluate_math (candidate-owned evaluate)

This example shows the `embedded_evaluate` stage mode: there is no
`validate.py`. The candidate program defines `evaluate(eval_inputs)`, and
`config.yaml` supplies the inputs, `cases: [0, 1, 2, 3]` with
`expected: [0, 2, 6, 12]`, that is `x * (x + 1)`.

Only the `arithmetic_rule` EVOLVE-BLOCK in `transform` is meant to change. The
seed's `x + 1` matches one of four cases, so it scores 0.25. A correct rule
scores 1.0. `initial_program_validity_policy: alphaevolve_strict` requires the
seed to evaluate as valid before search starts.

Because the candidate owns the scoring code, this mode trusts the candidate's
evaluate. It is a contract demonstration, not a tamper-resistant benchmark. Use
an external `validate.py` stage when scores must not depend on candidate code.
The inputs are fixed and evaluation is deterministic. There is no held-out
split.

Ported from the experimental repository without changes to the seed or config.
