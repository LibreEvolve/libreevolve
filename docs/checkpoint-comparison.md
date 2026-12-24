# Declared checkpoint comparisons

`Declaration` pairs a version 1 `CheckpointMetadata` with a baseline label,
seed, positive integer budget and opaque budget unit. `mismatches` reports, in
fixed order, differences in task, evaluator, base, tokenizer, seed, budget and
budget unit. An empty result means only that those caller-declared controls
match. Baseline and other checkpoint identities may differ; callers must examine
those identities and determine whether their intended comparison is meaningful.
Identifiers and units are exact, case-sensitive strings; there is no unit
conversion. The result is symmetric and does not score outcomes or identify
negative transfer.

These are fictional, inert declarations, not authenticated identities, proof of
matching runs, training, benchmark results or reproducibility. No weights,
provider, evaluator or generated code is read or executed. Do not include secrets
or private evaluator details in declarations.
