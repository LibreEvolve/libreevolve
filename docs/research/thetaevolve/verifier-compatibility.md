# Verifier identity declarations, v1

This is a proposed, declaration-only comparison contract, not an evaluator, a
certificate, a runtime feature, or evidence of compatible implementations or
benchmark results. [Fictional pairs](verifier-cases.json) and their offline
tests exercise the rules below. They are small examples of the immutable
evaluator requirement: an evaluator must be named at a fixed revision before
two declarations can match. Equal moving branch aliases such as `main` do not
establish that pin, while distinct valid pins remain a mismatch. The examples
accept only the existing fictional revision label and lowercase 64-character
SHA-256 digest form for evaluator revisions; accepting their syntax does not
verify that either identifies real or immutable bytes. The checker is local to
these examples and does not define a production grammar. It checks declaration
syntax and field agreement only; it neither verifies an evaluator nor says
anything about evaluator runtime or training behavior. The existing
[source dossier](README.md) pins ThetaEvolve arXiv 2511.23473 v1, PDF SHA-256
`8e74933b2a4dddbf80a063fb88438c95b62b982a5167bbb77213ce1e3839715d`;
the [source comparison](../2511-23473-comparison/README.md) pins upstream
commit `7c12898f5d7627af403e3aca643af76199fb5c20`. Neither pin proves which
code produced a reported result. See also the [semantics note](../2511-23473-semantics/README.md).

## Required declaration

Each side is a JSON object with `schema` exactly
`libreevolve.verifier_declaration.v1` and the following required objects and
nonempty string fields. Digests are exactly 64 lowercase hexadecimal SHA-256
characters; they identify claimed bytes, not authenticated provenance.

| Object | Required fields | Meaning |
| --- | --- | --- |
| `source` | `paper_id`, `version`, `pdf_sha256`, `locator` | Source identity and precise section, figure, or other locator. |
| `evaluator` | `identifier`, `revision` | Evaluator identity and immutable revision or digest; a moving alias such as `main` is not a pin, and a task name alone is insufficient. |
| `objective` | `convention`, `direction`, `tolerance` | Named semantics, optimization direction and nonnegative finite decimal string. |
| `input` | `identifier`, `sha256` | Identity and digest of exact input bytes, including any relevant task configuration. |
| `output` | `claim_id`, `producer`, `artifact_sha256` | Claimed output identity, producer and digest of exact output bytes. |

All identity fields are compared exactly and case-sensitively. Comparison
requires equal source, evaluator and input fields and equal objective
convention and direction; tolerances compare by exact decimal value, so `0`
and `0.0` match. The output fields must be present and well formed on both
sides, but may differ: they identify the separate claims being compared, not
the evaluator identity. No digest is checked against artifact bytes here.
Additional fields have no v1 meaning and cannot establish compatibility. A
match means only that the specified declarations agree, not that source,
input, execution or output claims are true, or that outcomes are equal.

The v1 vocabulary is intentionally narrow:

| Convention | Direction | Tolerance | Meaning |
| --- | --- | --- | --- |
| `circle-strict` | `maximize` | `0` | Nonnegative radii, unit-square containment and pairwise non-overlap without tolerance. |
| `circle-tolerant` | `maximize` | `0.000001` | ThetaEvolve's reported absolute tolerance for boundary and overlap deviations. |
| `c3-earlier` | `minimize` | `0` | `abs(2n * max(c_k) / S²)`; the paper's characterization of the earlier convention. |
| `c3-corrected` | `minimize` | `0` | `2n * max(abs(c_k)) / S²`, the corrected convention. |

For C3, `S` is the sum of heights and must be nonzero; samples, indices and
discretization must be included in the identified input/configuration. The
zero tolerance here declares no additional comparison tolerance; it does not
assert exact numerical arithmetic. A tolerant circle pass does not prove strict
acceptance, and the authors' reported radius shrink requires independent
checking. The C3 conventions differ for signed samples, and the earlier
convention is a secondary characterization, not a verified AlphaEvolve
implementation. The [semantics note](../2511-23473-semantics/README.md)
explains both distinctions and the limitations of conversion claims.

## Invalid inputs and trust boundary

Missing, null, empty or wrong-type required fields, malformed digests, unknown
schemas or conventions, non-finite or negative tolerances, and a direction or
tolerance inconsistent with the vocabulary are invalid. Malformed JSON or
duplicate keys must be rejected before comparison. Invalid declarations yield
no compatibility claim, including when both are identically incomplete; a
well-formed mismatch also yields no match. No default, inference, execution,
repair or output creation is authorized for a rejected declaration.

Future evaluation needs its own authorized design and independent review:
verify source and artifact bytes and bind outputs to inputs, evaluator,
configuration and execution records; record dependencies, environment,
resource budget and failures. Treat candidate code and all submitted inputs
and outputs as untrusted. A local subprocess is not a security sandbox; a
future runner needs an appropriate isolation boundary, resource and time
limits, controlled network and filesystem access, and held-out cases protected
from candidate code and prompts. Refusals, crashes, timeouts, malformed or
non-finite results must remain failures rather than scores. These are future
requirements, not a claim that isolation or evaluation exists here.
