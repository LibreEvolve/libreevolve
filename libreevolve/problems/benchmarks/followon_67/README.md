# Follow-on 67 mathematical problems: audit (engineering preview)

[`followon_67_problems.json`](followon_67_problems.json) indexes the 67
problems in B. Georgiev, J. Gómez-Serrano, T. Tao and A. Z. Wagner,
*Mathematical exploration and discovery at scale*
([arXiv:2511.02864v3](https://arxiv.org/abs/2511.02864v3), Section 6). Each
entry is matched to a page of the companion
[Repository of Problems](https://github.com/google-deepmind/alphaevolve_repository_of_problems)
and its notebook, pinned to a repository commit. The lint is
[`followon_67_suite.py`](../followon_67_suite.py) (issue #343).

Each entry records:

- the stable ID `ae-math-NN`, which is the repository page number;
- the paper locator: Problem 6.1 to 6.65, then the bonus subsections 44.1 and 44.2;
- the objective, its direction, and which side of the constant it bounds;
- the evaluation contract: what a candidate outputs, its constraints, and
  `exact`, `floating_point`, `mixed` or `unspecified` scoring;
- the reported best, previous best and later best values, with citations;
- the repository's own status for the page, if `status.json` lists it;
- LibreEvolve's status.

## Statuses

| Status | Meaning | Count |
|---|---|---|
| `bundled_verified` | A bundled problem registered as a `libreevolve benchmark`, with named tests | 1 |
| `verifier_only` | An offline verifier for an instance of the problem, with named tests | 8 |
| `contract_only` | Contract recorded from the source; no LibreEvolve verifier | 52 |
| `not_attempted` | No verifier, and the source declares no scoring rule to implement | 6 |

- `bundled_verified`: circle packing in the unit square, n = 26 (`circle_packing`).
- `verifier_only`: [Nikodym sets](../nikodym_verifier.py) over small prime
  fields within enumeration limits (`ae-math-01`, excluding Kakeya sets and
  extension fields), kissing number in dimension 11, the Tammes problem
  (spherical codes), shape packing, Heilbronn in a fixed box and in a convex
  region, finite sum-difference sets of 2 to 512 elements, and bounded rational radial
  Fourier sign checks in dimensions 4, 8 and 24. The Fourier checks can
  be inconclusive and do not score density bounds.
  For shape packing (`ae-math-35`), the [verifier](../hexagon_packing.py)
  checks only exact packings of 11 or 12 unit regular hexagons inside a
  regular hexagon of the claimed side length.

A linked verifier covers an instance of the problem. It does **not** mean
LibreEvolve reproduced or checked any reported value. Only simple baselines
are checked. Reported values are the authors' numbers.

## Values

A value is `sourced` when the number was found in the cited problem's text of
the arXiv v3 HTML. Otherwise its state is one of two:

- `not_applicable`: the problem has no numeric record, such as a conjecture
  probe or a strategy;
- `unsourced`: the cited text gives no number. This audit leaves those values
  empty rather than inventing them.

## Page 68

The repository has 68 problem pages for 67 problems. Page 68 repeats page 67's
title ("Logic puzzles") with a placeholder notebook link and no paper link,
and `status.json` does not list it. It is recorded under `excluded_pages` and
not counted.

## Rights

Objectives, contracts and notes are paraphrased. No page text, notebook code
or bound table is reproduced. The paper is CC BY 4.0. The repository's code is
Apache-2.0.

## Checking

```bash
python -m libreevolve.problems.benchmarks.followon_67_suite
pytest tests/benchmarks/test_followon_67_suite.py --tb=short
```

The lint runs offline. It fails if any of these is wrong:

- the IDs (67, unique, in order) or the paper locators;
- an enumeration value;
- a repository status, compared with a copy of `status.json` kept in the module;
- a citation;
- a status rule;
- a linked problem directory, verifier symbol or `file::test` node that does
  not exist.

Each linked verifier also runs once on a deterministic valid baseline.
