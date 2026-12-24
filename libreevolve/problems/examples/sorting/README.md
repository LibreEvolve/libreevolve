# Sorting quickstart (engineering preview)

Implement `sort_list(lst: list) -> list`, returning the integers of `lst` in
ascending order. Ported from the experimental repository's `sorting` example.
It is a small quickstart for the evolution loop, not a hard benchmark: the
seed is a correct bubble sort and already scores 1.0.

## Verifier

`validate.py` is stdlib-only and deterministic:

- 13 fixed cases: the empty list, one element, duplicates, negatives,
  already-sorted and reverse-sorted input, and three pseudo-random lists (20,
  57 and 200 integers) drawn from a run-local `random.Random(257)`. The
  process-global random generator is never reseeded.
- Each call gets a fresh copy of the case, and the returned list is copied
  before it is checked.
- `accuracy` is the fraction of cases whose result equals `sorted(case)`
  exactly. It is recomputed from the returned lists; nothing the candidate says
  about its score is read.
- A candidate is valid when it defines `sort_list` and every call returns a
  plain `list` without raising. A wrong but well-formed result stays valid,
  lowers `accuracy` and is listed in `outputs.failures` with a typed reason:
  `wrong_length`, `non_integer_element` (bools included), `not_a_permutation`
  or `unsorted`.
- An invalid candidate scores 0.0 with one typed reason in `outputs.reason`:
  `candidate_load_failed`, `missing_sort_list`, `candidate_raised` or
  `malformed_output`.

The experimental validator marked a candidate invalid unless every case
passed. Here a wrong answer is a low score, not an invalid candidate, as in the
`hello_world` example.

Entry points: `evaluate(code)` is the cascade validator and runs under the
engine's validator subprocess and evaluator timeout (`eval_timeout_sec`).
`reference_cases(root)` and `reference_score(root, cases, outputs)` let the
same file be the verifier of a hash-pinned reference bundle
(`libreevolve.core.reference_verifier`). Put only `validate.py` in the bundle
(for example as `verify.py`), never the seed.

## Boundary

Local subprocess execution is not a security sandbox. Direct `evaluate` calls
run candidate code in the caller's process. The cases are public, so this
example has no held-out set.
