# Offline bin-packing distribution comparison

`libreevolve.problems.benchmarks.binpacking_distributions` is an opt-in
engineering-preview utility. It creates variable-length integer cases at
capacity 120: uniform items, clipped Weibull samples (scale 45, shape 1.5),
and shuffled exact-fill triplets with every item between 31 and 59. Each
triplet case has a known optimum equal to its number of triplets. These are
synthetic cases, not the OR-Library datasets.

`distribution_splits(training_seed, reporting_seed)` requires distinct integer
seeds and uses a separate local random generator for each split. Identical
cases can still occur by chance; distinct seeds are not a secrecy guarantee.
Keep reporting cases outside candidate workspaces, prompts, selection,
search feedback and stopping decisions. This module is not connected to the
search loop or the alpha reports; the caller is responsible for preserving
that separation when using the reporting split after search.

`first_fit(case)` and `best_fit(case)` return packings in input order.
`compare_packings(cases, packings)` verifies every result before returning
per-family totals: bins used, volume bound, L2 bound, stronger bound and the
ratio of total bins to the sum of per-instance stronger bounds. A family
containing only empty cases has ratio 1. Invalid packings raise `ValueError`.
These ratios are upper bounds on the ratio to the unknown optimum, not measured
optimality gaps. The module does not execute candidate code, and does not alter
the onboarding validator, fixed corpora or default scores.
