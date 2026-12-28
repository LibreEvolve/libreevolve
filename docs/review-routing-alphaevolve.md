# Proposed AlphaEvolve scientific claim review routing

This proposal is for the engineering preview; it does not change repository
governance or assign reviewers. It describes review of a scoped scientific or
parity claim, not evidence that such a claim has been established. Follow
[contributing](contributing.md), the [release checklist](release-checklist.md),
and the [public sharing ADR](adr/0001-public-share-boundary.md) separately.

## Route and examine

1. The author specifies the exact claim, limitations and intended comparison,
   identifies the full candidate commit and assembles the evidence inventory:
   methods, inputs, evaluation, results and reproducibility information. Label
   offline, live and other evidence accurately; keep held-out data protected.
   Cite accessible, appropriately sanitized references and SHA-256 digests of
   the exact artifact bytes. Identify missing evidence instead of inventing it.
2. Route the same frozen claim and inventory to two independent people, one
   scientific reviewer and one engineering reviewer. Neither may be an author
   and they must be distinct from each other. Disclose conflicts; a conflicted
   or unavailable reviewer must be replaced by an independent person. An
   author cannot self-review or substitute a second role for independence.
3. The scientific reviewer examines the claim's scope, source and comparison,
   assumptions, experimental design, baselines, metrics, uncertainty,
   held-out separation, interpretation and whether evidence supports the
   stated conclusions. The engineering reviewer examines the exact source,
   artifact provenance, commands, configuration, reproducibility, evaluation
   implementation, boundaries and whether recorded results match the bytes.
   Each records limitations and a decision on the same revision and inventory.
4. Both independently verify the intended repository and full candidate head,
   retrieve the referenced evidence, recompute its digests and compare the
   results with the inventory and their own decision. A digest identifies bytes
   only; it does not authenticate a person, establish provenance or prove a
   scientific conclusion. Verify identities and evidence through appropriate
   independent channels; these JSON declarations are not authentication.

## Decision and invalidation

Each decision is `approved`, `changes_requested`, or `pending`, with reviewer,
full revision and the complete reference-to-digest mapping. A record is
complete only when both distinct independent reviewers approve the exact
current revision and identical nonempty inventory, after the substantive
checks above. A missing artifact, unresolved conflict, self-review, absent
review, digest mismatch, stale revision or disagreement blocks the claim.
Record the reason and outstanding work; do not treat silence as approval.
Resolve disagreement through further evidence or revision and independent
review, retaining the prior decisions for audit. Never average opposing votes.

Any source, claim, evidence inventory or artifact change invalidates both
previous approvals for the new candidate, even if one reviewer thinks it is
immaterial. Freeze a new inventory and revision, recompute digests, and obtain
fresh decisions from both roles. Recheck exact head and artifact bytes at the
point of use; if either changes concurrently, block and restart review. Keep
historical decisions labeled stale rather than rewriting them.

A complete record is a review outcome only. It authorizes no merge, release,
deployment, public sharing or marketing. The release checklist requires its
own exact-head hosted checks and approvals. The public sharing ADR separately
requires an operator's affirmative action bound to the canonical full payload,
a separate choice for any source link, a private receipt and its allowlist;
review records do not replace those steps. Offline checks do not establish live
model results or hosted CI, and no private paths, prompts or credentials belong
in shared evidence.

## Fictional records

These JSON examples use invented identities and digests; no actual review or
artifact is represented. `revision` is a full 40-character commit ID. Evidence
references are unique labels and each digest is `sha256:` followed by 64 lower
case hexadecimal characters. Both decisions repeat the entire reference to
digest map. `state` is an informative summary, not an authorization; actual
completeness additionally requires independent substantive verification.

Complete structural example:

```json
{
  "state": "complete",
  "claim": "Fictional scoped comparison",
  "author": "author-example",
  "revision": "1111111111111111111111111111111111111111",
  "evidence": [
    {
      "ref": "claim-and-method",
      "digest": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    {
      "ref": "evaluation-artifact",
      "digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    }
  ],
  "decisions": {
    "scientific": {
      "reviewer": "scientist-example",
      "status": "approved",
      "revision": "1111111111111111111111111111111111111111",
      "evidence": {
        "claim-and-method": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "evaluation-artifact": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    },
    "engineering": {
      "reviewer": "engineer-example",
      "status": "approved",
      "revision": "1111111111111111111111111111111111111111",
      "evidence": {
        "claim-and-method": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "evaluation-artifact": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }
}
```

Blocked example: the scientific approval is stale after a source change and
engineering requests changes. Both decisions must be renewed for the current
revision after the evidence and disagreement are addressed.

```json
{
  "state": "blocked",
  "claim": "Fictional scoped comparison",
  "author": "author-example",
  "revision": "2222222222222222222222222222222222222222",
  "evidence": [
    {
      "ref": "claim-and-method",
      "digest": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    {
      "ref": "evaluation-artifact",
      "digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    }
  ],
  "decisions": {
    "scientific": {
      "reviewer": "scientist-example",
      "status": "approved",
      "revision": "1111111111111111111111111111111111111111",
      "evidence": {
        "claim-and-method": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "evaluation-artifact": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    },
    "engineering": {
      "reviewer": "engineer-example",
      "status": "changes_requested",
      "revision": "2222222222222222222222222222222222222222",
      "evidence": {
        "claim-and-method": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "evaluation-artifact": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      }
    }
  }
}
```
