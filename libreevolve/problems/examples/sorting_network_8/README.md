# Sorting network, n = 8 (engineering preview)

Find a 8-input sorting network with as few comparators as possible and, among
those, as little depth as possible. Ported from the experimental repository's
`sorting_network_8` example with a stricter verifier.

Candidate interface: `network(n: int = 8) -> list[tuple[int, int]]`. The
cascade calls `network(8)`. Each comparator `(i, j)` uses distinct plain ints
in `0..7`; it puts the smaller value on wire `min(i, j)`, so pair order
does not matter.

The seed is bubble sort as a network: 28 adjacent comparators, depth 13.
It is valid and deliberately far from the best known networks.

## Verifier

`validate.py` is stdlib-only and deterministic:

- Correctness is checked exhaustively with the 0-1 principle (Knuth, *The Art
  of Computer Programming*, Vol. 3, 2nd ed., Section 5.3.4): all
  `2**8 = 256` binary inputs are run through the network as bit masks.
  Nothing is sampled.
- Limits: at most 64 comparators (checked before any comparator is read) and
  depth at most 28. Depth counts parallel layers with each comparator in the
  earliest layer after every earlier comparator on one of its wires.
- A rejection gives exactly one typed reason in `outputs.reason`:
  `candidate_load_failed`, `missing_network`, `candidate_raised`,
  `malformed_output`, `too_many_comparators`, `malformed_comparator`,
  `comparator_out_of_range`, `self_comparator`, `too_deep` or `unsorted`.
  An `unsorted` rejection also reports the first binary input left unsorted
  and how many of the 256 inputs were sorted. Invalid networks score 0.0.
- A valid network with `c` comparators and depth `d` scores
  `network_score = 1 - (c * 29 + d) / (65 * 29)`. Fewer
  comparators always score higher, and depth breaks ties. The score,
  `comparator_count` and `depth` are recomputed from the returned
  comparators; nothing the candidate says about itself is read.

The experimental validator gave unsorted networks partial credit for the
fraction of binary inputs they sorted, and scored them as networks. Here an
unsorted network is invalid.

Entry points: `evaluate(code)` is the cascade validator and runs under the
engine's validator subprocess and evaluator timeout (`eval_timeout_sec`); a
hanging `network` ends with the evaluator's `timeout` error.
`reference_cases(root)` returns `[8]` and `reference_score(root, cases,
outputs)` verifies the candidate's JSON output, so the same file can be the
verifier of a hash-pinned reference bundle
(`libreevolve.core.reference_verifier`). Put only `validate.py` in the bundle
(for example as `verify.py`), never the seed.

## Published reference values

For 8 inputs, the minimum number of comparators is 19 and the minimum depth
is 6 (Knuth, *The Art of Computer Programming*, Vol. 3, 2nd ed., 1998,
Section 5.3.4, which reports both bounds as proven optimal for n = 8).

These numbers are cited reference values only. LibreEvolve makes no claim to
have reached or reproduced them. The test suite checks known-good fixture
networks with this verifier; that is a check of the verifier, not a result
of evolution.

## Boundary

Local subprocess execution is not a security sandbox. Direct `evaluate` calls
run candidate code in the caller's process. The problem is a single public
instance, so there is no held-out set.
