# Theoretical-CS hardness verifiers (engineering preview)

Exact, offline verifiers for two kinds of combinatorial objects used in
hardness-of-approximation work such as arXiv:2509.18057, *Reinforced
Generation of Combinatorial Structures: Hardness of Approximation*. Both are
deterministic and use only integer and rational arithmetic. They import no
search, sampling or LLM code.

## Ramanujan graphs (`ramanujan_verifier.py`)

`verify_ramanujan_graph(n, edges, require_ramanujan=True, claimed_lambda_bound=None)`
checks a graph on the vertices `0..n-1` (at most 64 vertices):

1. **Structure.** It must be a simple graph (no loops, no repeated edges), be
   `d`-regular with `d >= 1`, and be connected. If any of these fails, the
   graph is rejected with an issue, and no spectrum is computed.
2. **Characteristic polynomial.** `det(xI - A)` is computed with integer
   Faddeev–LeVerrier steps, and every division is checked to be exact.
3. **Exact eigenvalues.** The polynomial is split by squarefree
   factorization (Yun's algorithm over Q). Every distinct eigenvalue is
   reported as:
   - an integer polynomial it is a root of;
   - its multiplicity;
   - a rational isolating interval `(lower, upper]`, found by Sturm
     bisection.

   Integer eigenvalues are reported as exact integers.
4. **Trivial eigenvalues.** The verifier confirms that `d` is a simple root
   of the polynomial, and that `-d` is a root exactly when the graph is
   bipartite. It then divides both out.
5. **Ramanujan certificate.** Call the remaining polynomial `q`. Write
   `q(x) q(-x) = t(x^2)`. The graph is Ramanujan if and only if `t` has no
   root above `4(d - 1)`. That condition is decided exactly with a Sturm
   count. A caller bound `|lambda| <= c`, with `c` rational, is certified in
   the same way against `c^2`.

No floating-point eigenvalue enters a verdict. Each `approx` field is the
midpoint of an isolating interval, for display only.

The classical baselines are `complete_graph`, `complete_bipartite_graph`,
`cycle_graph`, `petersen_graph` and `heawood_graph`. Their spectra are
textbook facts, and the tests check them.

## MAX-k-CUT gadgets (`gadget_verifier.py`)

`verify_max_k_cut_gadget(k, primary, auxiliary, accepting, edges, ...)`
checks a reduction:

- **Source constraint.** A truth table over `{0..k-1}^primary`, given as
  the list of accepting tuples.
- **Target instance.** A weighted MAX-k-CUT instance on the primary and
  auxiliary variables. An edge counts toward the value when its endpoints
  get different labels.

The verifier enumerates all `k^(primary + auxiliary)` labelings, up to 2^20
of them. It reports these exact rationals:

- **Completeness:** the minimum over accepting assignments of the best
  auxiliary value.
- **Soundness:** the maximum of the same quantity over rejecting
  assignments.
- **Gap and ratio:** `gap` is completeness minus soundness, and `ratio` is
  soundness divided by completeness.

It also reports whether completeness is uniform, and witness labelings.

A gadget is `valid` only if completeness exceeds soundness and every
optional claim is met:

- completeness is at least `claimed_completeness`;
- soundness is at most `claimed_soundness`;
- the ratio is at most `claimed_ratio`.

The baselines are `single_edge_gadget(k)` and `odd_path_gadget(length)`.
Both are elementary gadgets for `x != y`.

## Records and command line (`validate.py`)

`verify_construction_record` takes a JSON record with these fields:

- `schema`: `"libreevolve.tcs_hardness.construction"`;
- `version`: `1`;
- `problem`: `"ramanujan_graph"` or `"max_k_cut_gadget"`.

It returns a `ValidationReport`. Records that are malformed or have unknown
fields fail closed instead of raising.

```bash
python -m libreevolve.problems.benchmarks.tcs_hardness.validate record.json
```

The exit status is 0 if every record is valid, 1 if any record is invalid,
and 2 if a file cannot be read.

## Honesty boundary

- These modules only **check** supplied objects.
- No result from arXiv:2509.18057 or any other publication is reproduced or
  claimed. The shipped baselines are simple classical constructions.
- Metric-TSP gadgets are not covered.
- Exhaustive gadget checking is limited to small gadgets.
- Graphs are limited to 64 vertices.
