# Sorting network, n = 9 (engineering preview)

Find a 9-input sorting network with as few comparators as possible and, among
those, as little depth as possible. Ported from the experimental repository's
`sorting_network_9` example with a stricter verifier.

Candidate interface: `network(n: int = 9) -> list[tuple[int, int]]`. The
cascade calls `network(9)`. Each comparator `(i, j)` uses distinct plain ints
in `0..8`; it puts the smaller value on wire `min(i, j)`, so pair order
does not matter.

The seed is bubble sort as a network: 36 adjacent comparators, depth 15.
It is valid and deliberately far from the best known networks.

## Verifier

`validate.py` is stdlib-only and deterministic:

- Correctness is checked exhaustively with the 0-1 principle (Knuth, *The Art
  of Computer Programming*, Vol. 3, 2nd ed., Section 5.3.4): all
  `2**9 = 512` binary inputs are run through the network as bit masks.
  Nothing is sampled.
- Limits: at most 81 comparators (checked before any comparator is read) and
  depth at most 36. Depth counts parallel layers with each comparator in the
  earliest layer after every earlier comparator on one of its wires.
- A rejection gives exactly one typed reason in `outputs.reason`:
  `candidate_load_failed`, `missing_network`, `candidate_raised`,
  `malformed_output`, `too_many_comparators`, `malformed_comparator`,
  `comparator_out_of_range`, `self_comparator`, `too_deep` or `unsorted`.
  An `unsorted` rejection also reports the first binary input left unsorted
  and how many of the 512 inputs were sorted. Invalid networks score 0.0.
- A valid network with `c` comparators and depth `d` scores
  `network_score = 1 - (c * 37 + d) / (82 * 37)`. Fewer
  comparators always score higher, and depth breaks ties. The score,
  `comparator_count` and `depth` are recomputed from the returned
  comparators; nothing the candidate says about itself is read.

The experimental validator gave unsorted networks partial credit for the
fraction of binary inputs they sorted, and scored them as networks. Here an
unsorted network is invalid.

Entry points: `evaluate(code)` is the cascade validator and runs under the
engine's validator subprocess and evaluator timeout (`eval_timeout_sec`); a
hanging `network` ends with the evaluator's `timeout` error.
`reference_cases(root)` returns `[9]` and `reference_score(root, cases,
outputs)` verifies the candidate's JSON output, so the same file can be the
verifier of a hash-pinned reference bundle
(`libreevolve.core.reference_verifier`). Put only `validate.py` in the bundle
(for example as `verify.py`), never the seed.

## Published reference values

For 9 inputs, the minimum number of comparators is 25 (M. Codish,
L. Cruz-Filipe, M. Frank and P. Schneider-Kamp, "Twenty-Five Comparators is
Optimal when Sorting Nine Inputs (and Twenty-Nine for Ten)", ICTAI 2014,
arXiv:1405.5754) and the minimum depth is 7 (I. Parberry, "A computer-assisted
optimal depth lower bound for nine-input sorting networks", *Mathematical
Systems Theory* 24, 1991). Minimum size and minimum depth are separate results;
they need not be reached by the same network.

These numbers are cited reference values only. LibreEvolve makes no claim to
have reached or reproduced them. The test suite checks known-good fixture
networks with this verifier; that is a check of the verifier, not a result
of evolution.

## Run-protocol files

`config.yaml`, `run_contract.json`, `benchmark_provider_profile.json` and
`benchmark_goal_prompt.json` describe how an operator could run this example.
The experimental originals named a specific provider model, a local sign-in
profile and a local transcript directory. Those were replaced with neutral
placeholders (`engine_default_lane`, `operator_supplied`). `config.yaml` lists
no backends, so the engine default applies. None of these files holds an
account, key, hostname or private path, and none is run evidence. Loading them
or running the offline tests makes no model request. A real run needs the
operator's explicit authorization, and its charges are not measured here.

## Boundary

Local subprocess execution is not a security sandbox. Direct `evaluate` calls
run candidate code in the caller's process. The problem is a single public
instance, so there is no held-out set.
