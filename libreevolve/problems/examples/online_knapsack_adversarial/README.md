# Online adversarial knapsack

This bundled offline toy task is part of the engineering preview. The candidate
returns a Boolean decision for each arriving item without receiving future
items or the stream length. Each accepted item consumes capacity permanently.
The deterministic seed reserves room for later arrivals according to current
value density. A stream can also stop after its low-density prefix, so reserving
capacity can hurt when better items never arrive.

The training evaluator scores each stream against an exact integer dynamic
programming oracle. The minimum of the per-stream ratios is the primary metric;
their arithmetic mean is secondary. When the optimum is zero the ratio is one,
since every feasible policy has value zero. These are scores on a few fixed
synthetic streams, not a competitive guarantee on arbitrary arrivals.

The `held_out/validate_holdout.py` module accepts frozen candidate source through
`evaluate_holdout(code)` for separate reporting. Those streams are not used in
search or copied by `libreevolve init --problem online_knapsack_adversarial`.
This split and the callback interface are not a security sandbox; use trusted
local candidate code only. This example makes no live-model or published-result
comparability claims.
