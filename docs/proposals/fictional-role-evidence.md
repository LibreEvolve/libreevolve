# Fictional role and evidence matrix

This is an independently authored engineering proposal for discussion. It is
not derived from a paper, a statement of current LibreEvolve behavior, an access
policy, or an authorization mechanism. The public engineering preview runs
candidate and validator code with host access; local subprocesses are not a
security sandbox. See [safety and scope](../safety.md). These examples contain
only fictional roles and metadata, not real identities or artifacts.

## Proposed responsibilities

A responsible operator would need to establish and verify an actual isolation
boundary before relying on any of these assignments. A role name in metadata
is a claim, not proof of identity or authority.

| Fictional role | Proposed responsibility | Proposed boundary |
| --- | --- | --- |
| worker | Submit an ordinary result and its declared provenance | No authority to change verifier definitions, cost limits, or sealed holdout material |
| custodian | Prepare and protect verifier, limit, and holdout configurations | Changes require a separate authorized review and recorded version |
| reviewer | Inspect change requests and evidence | Review alone does not grant write access or prove isolation |

## Evidence matrix

| Claim to assess | Evidence to seek | What it cannot establish alone |
| --- | --- | --- |
| Worker result belongs to an expected run | Run ID, artifact digest and expected configuration version | Authenticity of the submitter or correctness of the result |
| Protected configuration stayed unchanged | Independently recorded before/after digests for verifier, limits and holdout | That no unauthorized read or transient modification occurred |
| A protected change was authorized | Change record linking reviewer, scope and version to an independently verified authorization decision | Enforcement by the runtime or the validity of self-declared identities |
| Invalid metadata was rejected | Deterministic examples with missing, unknown, mismatched and tampered declarations | A real access-control boundary or an actual execution |

Digests identify bytes only when compared with an independently trusted expected
value; they do not authenticate the origin. Missing evidence, ambiguous role or
operation names, and mismatched versions or digests should prevent promotion
until resolved. Avoid including held-out contents or sensitive data in receipts.

## Illustrative metadata decisions

These examples describe a proposed *declaration check*, not permissions or
runtime enforcement. All labels and digests are fictional. `expected_digest`
represents an independently supplied comparison value, not a field trusted
because the claimant provided it. A check would reject unknown fields and
values, missing fields, and unequal digests before considering the matrix.

| Claimed role | Operation | Artifact | Digest matches expected | Proposed result |
| --- | --- | --- | --- | --- |
| worker | submit | result | yes | allow declaration |
| worker | modify | verifier | yes | deny |
| worker | modify | cost-limit | yes | deny |
| worker | modify | sealed-holdout | yes | deny |
| custodian | propose-change | verifier | yes | allow declaration for review |
| worker | submit | result | no | deny |
| unknown or missing | any | any | any | deny |

An allowed declaration records a well-formed proposal only. It does not grant
access, confirm a review, authenticate a role, prove immutability, or establish
that an operation occurred. Actual enforcement and independent security review
are separate work; this document provides no evidence that they exist.
