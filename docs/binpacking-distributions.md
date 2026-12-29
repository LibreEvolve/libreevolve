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
Ratios to lower bounds are upper bounds on the ratio to the unknown optimum,
not measured optimality gaps.

For a baseline comparison, call `compare_against_baselines(cases, packings)`
once per split. Keep the training report separate from the reporting result
for the frozen candidate. Each family reports bins divided by the summed L1
and L2 bounds for the supplied packing, first-fit and best-fit. The two
`supplied_to_*` ratios divide the supplied bin count by the corresponding
baseline count, so a value below one means fewer bins than that baseline.
The module does not execute candidate code or alter the onboarding validator,
fixed corpora or default scores.
