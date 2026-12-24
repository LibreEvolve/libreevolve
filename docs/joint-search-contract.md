# Joint search and intermediate-result contract

`libreevolve/problems/intermediate_result.py` defines the bookkeeping contract
for a paired (joint) search: two elements, such as a constructor and the search
heuristic that drives it, advanced side by side.

- `ArtifactIdentity` (`problems/abstractions.py`) names an artifact by a
  lowercase SHA-256 digest and a `ConstructorRole`. It can be built from bytes,
  a `CandidateWorkspace`, a `Program` or a loaded `Problem` seed, and checked
  again with `verify_bytes`, `verify_workspace` or `verify_program`. The
  workspace digest uses the same canonical encoding as the loop's
  `workspace_sha256`.
- `ElementDeclaration` carries an identity, its direct parent, a total integer
  `budget`, the amount `spent`, and optional `StageBudget` entries whose limits
  must fit inside the total and whose usage must add up to `spent`.
- `IntermediateResult` is a snapshot of both elements; the two identities must
  differ.
- `JointSearch` is the runtime ledger. Roots have no parent. Each `advance`
  must extend the current head of one element, keep its role, charge a
  positive cost against the element budget (and the named stage, which is
  required exactly when stages are declared), and introduce an identity and
  name not already used in either lineage. `advance_program` derives the
  child identity from a `Program` and, when the head is bound to a program,
  requires `program.parent_id` to name it.
- `JointSearch.to_record()` produces a JSON-safe record
  (`schema: libreevolve.joint_search`, `version: 1`). `from_record` rejects
  unknown or missing fields and rebuilds the ledger by replaying every step
  through the same checks, so reordered, over-budget or mis-parented steps
  fail.

## Limits

This is bookkeeping, not a search. Nothing here runs candidates, schedules
model calls, or is wired into `core/loop.py`; that runtime integration,
evaluation and any scientific reproduction remain separate work. A valid
ledger is not evidence that a search improved anything. Digests are compared
with content only when a caller passes that content to a `verify_*` method;
replay from a record checks structure, budgets and lineage, not bytes.
Program `parent_id` checks happen when steps are recorded and are not
re-derived during replay.
