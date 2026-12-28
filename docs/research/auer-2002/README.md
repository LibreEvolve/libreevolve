# Auer, Cesa-Bianchi and Fischer: offline source record

The issue identifies Peter Auer, Nicolò Cesa-Bianchi and Paul Fischer,
*Finite-time Analysis of the Multiarmed Bandit Problem* (2002), DOI
[10.1023/A:1013689704352](https://doi.org/10.1023/A:1013689704352).
The title, year and DOI are supplied by issue 118; they have not been checked
against the primary source here. No paper is included or redistributed.

## What the citation supports in this repository

The source comment on [`LLMEnsemble`](../../../libreevolve/llm/ensemble.py)
cites UCB1 as inspiration for a UCB-style backend routing heuristic. It does
not establish that LibreEvolve implements the paper's algorithm exactly, that
its results apply, or that any result was independently reproduced. The
following are observations of the local code, not claims about the paper.

- The constructor defaults to `strategy="ucb1"`, `explore_coeff=1.0` and
  shared scheduler state; the default reward-accounted role is `mutation`.
  [`LLMEnsemble.generate`](../../../libreevolve/llm/ensemble.py) applies
  role eligibility and exclusions, and can use a configured weighted route
  instead of the selection formula below.
- [`LLMEnsemble._select_backend`](../../../libreevolve/llm/ensemble.py) first
  selects an eligible backend with zero counts. An unseeded tie uses the first
  index; a configured selection seed breaks actual ties. Once all eligible
  arms have counts, the default score is `wins[i] / counts[i] + c *
  sqrt(log(total + 1) / counts[i])`, using the total before this selection.
  The highest score wins; ties prefer fewer counts, then use the same tie
  rule. Other strategies have their own selection behavior.
- For reward-accounted roles, the selection increments the total before the
  backend call. A successful call increments the backend count; a failed
  backend increments it when no retry remains, while retries on that backend
  do not each add a count. A fallback selects another backend separately.
  Non-accounted roles do not update these selection counts. Role-scoped mode
  uses role-specific counts, wins and total; the shared mode uses global state.
- [`LLMEnsemble.record_reward`](../../../libreevolve/llm/ensemble.py) accepts
  finite non-negative feedback and caps the applied reward at 1.0. It claims
  an unrewarded successful call for the specified backend, using its call ID
  when supplied or the oldest available call otherwise; a duplicate or
  mismatched claim is rejected. Applied reward adds to backend wins and, when
  associated, role wins. Selection and feedback therefore need not occur at
  the same time.
- In the evolution loop, [`_backend_reward`](../../../libreevolve/core/loop.py)
  calculates child minus parent fitness when both are finite. It gives
  `max(0, difference)` only when the child is valid and archive admission is
  true; otherwise reward is zero. The loop admits the child before computing
  this feedback, may apply a duplicate penalty, and
  [`_record_mutation_backend_reward`](../../../libreevolve/core/loop.py)
  passes the mutation backend index and captured call ID to `record_reward`.

For example, suppose a valid child scores 0.6 and its parent 0.4, but an
existing archive cell has a better occupant and admission rejects the child
with `not_improving_cell`. The raw improvement is 0.2, but eligibility is
false and the backend receives 0.0, not 0.2. This is a worked consequence of
the code, not an experiment. In the absence of a duplicate penalty, an
admitted valid child with the same finite scores would yield 0.2 before the
scheduler cap.

Existing offline checks include
[`test_mixed_provider_ensemble_routes_roles_and_learns_from_rewards`](../../../tests/llm/test_ensemble.py)
for exploration and reward routing with fake providers,
[`test_failed_provider_is_classified_and_does_not_get_reward`](../../../tests/llm/test_ensemble.py)
for a failed provider, and
[`test_not_improving_and_invalid_candidates_never_reach_sampling`](../../../tests/population/test_archive_admission.py)
for archive rejection. These tests illustrate their local contracts; they do
not validate a theorem or constitute a live model test.

## Interpretation and evidence still needed

Inference: the feedback depends on changing parents and archive contents,
validity, admission and possibly duplicate penalties; selection can also be
restricted by roles, retries and failures. These observations do not establish
the stochastic assumptions or performance bound of any theorem. The code's
configurable exploration coefficient and selection/accounting rules are part
of a local adaptation. No regret guarantee for this heuristic has been
established here.

The following remain **unverified** and require primary evidence:

- The exact edition and publication details associated with the DOI, and
  authoritative rights or licensing for that edition.
- A lawful, publicly accessible, clearly identified PDF, its provenance and
  a digest calculated from the actual retrieved bytes. No PDF digest is pinned.
- The precise assumptions, theorem statements, bounds and their theorem,
  section and page locators in that edition, including the conditions under
  which any author-reported result holds.
- Independent verification of the paper's results and their applicability to
  this implementation. A maintainer or researcher must obtain and assess the
  primary evidence; this offline record makes no such claim.
