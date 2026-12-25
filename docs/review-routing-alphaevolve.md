# Independent review of AlphaEvolve claims

LibreEvolve is an **engineering preview**. Before publishing a new or stronger
claim about a capability or result, identify the precise statement in the
[parity matrix](program/alphaevolve-recreation/parity-matrix.md) and the
corresponding passage in the [source record](research/2506.13131/source.md).
Separate what the software can execute from what a measured comparison shows.
Review each claim on its own evidence.

## Who reviews what

The author supplies a reproducible procedure and the proposed wording. A
maintainer routes the same candidate to **two distinct reviewers**. Neither
may have authored the change, produced the submitted results or stand in for
the other. Each reviewer records a separate decision and cites the checks
they ran. A shared login alone cannot establish independence. A reviewer
who writes a fix must hand off that review.

| Reviewer | Required check |
| --- | --- |
| Engineering | Build the pinned revision in a clean checkout. Reproduce the relevant behavior from the installed package. Run the named tests, check that they collected and exercised the claimed path, and try a negative control such as a modified export. Record the actual outcomes and the limits of the environment. |
| Scientific | Trace the proposed wording to the source and independently check the metric, data split, evaluator and stopping rule. For performance claims, rerun or rescore the candidate, seed and baseline on identical cases. Account for seeds, failed attempts, resource budgets, uncertainty and selection before seeing held-out scores. Narrow the conclusion to what those observations support. |

A reviewer who cannot reproduce a necessary observation records a gap. A
replay can establish that a saved proposal traversed the loop. It cannot
establish that a live ensemble generated new proposals or beat a baseline.
For example, the [installed workflow check](program/alphaevolve-recreation/verifier-records/ae-v05-pr-623-installed-wheel-preflight.json)
could support a statement about offline execution of AE-C01. A live
multi-generation claim needs separate evidence.

## Bind the decision to the code

1. Read the PR's current base and head commit IDs from the forge. Fetch both
   into an isolated checkout. Compare the full head ID with the checked-out
   commit and the test run's source revision. In a clean **PR head**
   checkout, set `base` and `head` to those full IDs and compute the
   expected integration tree. Stop on a mismatch or merge conflict.

   ```bash
   test "$(git rev-parse HEAD)" = "$head" || exit 1
   tree=$(git merge-tree --write-tree "$base" "$head") || exit 1
   printf '%s\n' "$tree"
   ```

   If CI tested a synthetic merge, fetch that exact commit as `ci_sha`.
   Instead of comparing its ID to the head, check both parents and its tree.

   ```bash
   test "$(git show -s --format=%P "$ci_sha")" = "$base $head" || exit 1
   test "$(git rev-parse "$ci_sha^{tree}")" = "$tree" || exit 1
   ```

2. Give both reviewers the same statement, source, inputs and candidate.
   Attach each decision to the exact head in the PR discussion, outside the
   tree being reviewed. Keep the two records and the referenced evidence
   available for inspection.
3. Immediately before merging, refresh the base, head, checks and open review
   threads. A new head, changed base or changed evidence invalidates the
   decision pair. Rerun the affected checks and obtain both decisions for
   the new candidate. Preserve all normal repository gates.
4. After integration, record the actual merge commit and compare its tree
   with the reviewed integration tree. A squash can change the commit ID.
   If the tree differs, hold the claim for a new review. Recheck the
   installed artifact on the merged revision before citing its results.

## Evidence for each decision

Use one record per role and claim in the review discussion. The table defines
the required fields for this manual policy. It does not extend the existing
verifier JSON format or imply automated enforcement.

| Field | Required value |
| --- | --- |
| `claim_id`, `statement`, `source` | Matrix ID, exact proposed wording and source section or figure. |
| `pr`, `base`, `head`, `integration_tree` | Public PR URL and three full 40-character hexadecimal Git object IDs. |
| `role`, `reviewer`, `independent`, `reviewed_at` | `engineering` or `scientific`, auditable public reviewer identity, explicit independence declaration and UTC timestamp. |
| `procedure`, `environment`, `mode` | Reproduction commands, selected test IDs, runtime and dependency versions, and the actual mode such as offline replay, simulation or authorized live execution. |
| `evidence` | Public evidence references with `sha256:` pins, input and artifact identities, expected and observed outcomes, negative controls, failed or skipped cases, and comparison budgets where relevant. Explain any inapplicable item. |
| `decision`, `limitations` | `accept`, `revise` or `blocked`, with a reason, unsupported conclusions and any remaining work. |

Accept only the precise statement that both reviewers accept on the same
candidate. A missing record, disagreement, failed control or unverifiable
identity leaves the claim pending. Return the finding to the author and
retain prior decisions when reviewing a correction.

For an accepted claim, link the two decisions and the merged result. Follow
the [matrix rules](program/alphaevolve-recreation/README.md) when adding a
fresh verifier record for an independently checked merged PR. Preserve the
reported outcome, limitations and LF-normalized record digest. Exclude
credentials, personal data, raw prompts and private research from the public
evidence. Keep the [release checks](release-checklist.md) separate. Review
provides no authorization to spend, contact a provider or publish a release.
