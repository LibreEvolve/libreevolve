# Optional model-update contract (pre-implementation)

This is the investigation contract for an optional, ThetaEvolve-style
model-update adapter, tracked in
[issue #217](https://github.com/LibreEvolve/libreevolve/issues/217). It is
separate from inference-only AlphaEvolve parity. It is **not an adapter**: the
repository contains no training loop, no checkpoint handling and no model
weights, and this contract authorizes no training, no model download and no live
evaluation.

[`libreevolve/model_update_contract.py`](../libreevolve/model_update_contract.py)
validates a declaration (schema `libreevolve.model_update_contract.v1`) that a
future adapter proposal must supply before any implementation or authorized
experiment. A valid declaration produces a deterministic receipt whose status is
always `declared_not_executed` and whose `execution_permitted` is always
`false`.

```bash
python -m libreevolve.model_update_contract docs/research/thetaevolve/model-update-declaration.fictional.json
python -m libreevolve.model_update_contract proposal.json baseline.json
```

The [fictional example](research/thetaevolve/model-update-declaration.fictional.json)
uses placeholder digests and names; it identifies no real task, evaluator or model.

## Source

The reference is [ThetaEvolve v1](https://arxiv.org/abs/2511.23473v1)
(arXiv:2511.23473v1, CC BY 4.0). Its
[§3.3–3.4](https://arxiv.org/html/2511.23473v1#S3.SS3) describe penalties for
invalid candidates and optional reward shaping, and
[§4.1](https://arxiv.org/html/2511.23473v1#S4.SS1) reports GRPO training with
asymmetric clipping, B parents by n responses per batch, a response-length cap,
and a limit on concurrent verifiers. These are the authors' reported methods,
summarized in the [source dossier](research/thetaevolve/README.md) and the
[upstream source comparison](research/2511-23473-comparison/README.md). The
contract names the fields a proposal must pin; it does not reproduce, endorse or
verify those settings, and nothing here is evidence of any RL result.

## Required declaration

| Section | What it fixes | Fail-closed rules |
| --- | --- | --- |
| `source` | Paper id and version, PDF SHA-256, upstream repository and full commit | Only `2511.23473` `v1`; a short or branch revision is rejected |
| `task`, `evaluator` | Task and evaluator id, version and SHA-256; optimization direction; tolerance | Digests must be lowercase hex SHA-256; tolerance is finite and nonnegative |
| `base_model` | Model id, pinned revision and weight digest | Mutable names such as `main` or `latest` are rejected |
| `rollouts` | Versioned rollout schema, parents per batch, responses per parent, token cap, temperature, seed | Positive integer bounds; the receipt reports `candidates_per_batch` = parents × responses |
| `reward` | `raw_score` or `normalized_clipped`, clip range | Invalid-candidate penalties must stay distinguishable (`preserve_negative_penalties: true`); a silent default reward is not a mode |
| `optimizer` | `grpo` with `clip_low <= clip_high` and a positive learning rate | Other algorithms are outside v1 |
| `resources` | Update steps, wall seconds, accelerator hours, concurrent verifiers, checkpoint bytes, network policy | All bounded and positive; held-out cases may never enter rollouts or rewards |
| `failure_handling` | An action for every failure kind | `abort` or `quarantine_sample` only; checkpoint-write failure, resource limit and cancellation must `abort` |
| `review` | Author and independent review record | `approved` or `changes_requested` need a reviewer other than the author and a full reviewed commit |
| `authorization` | Training, live evaluation, model download | All must be `false` and `reference` `null` in v1 |

Unknown or missing fields, duplicate JSON keys and non-finite numbers are
rejected with a stable `reason` code on `ModelUpdateContractError`.

## Matched identities

A comparison between an update run and a baseline is meaningful only when they
name the same source, task and evaluator. `compare_identity` (or the second CLI
argument) reports every differing field among the paper id, version and digest,
the task id, version and digest, and the evaluator id, version, digest, direction
and tolerance. A shared task name is not enough: the paper's corrected third
autocorrelation objective and its tolerant circle-packing task both differ from
same-named variants. A match compares declared identities only; it does not
re-hash the files behind them.

## Open gates

Every receipt lists `adapter_not_implemented` and
`no_authorized_live_evidence`, and `independent_review_not_approved` until the
review status is `approved`. No offline declaration can close the first two.
Acceptance of the adapter itself still requires an independently reviewed
implementation, deterministic positive and negative tests, matched task and
evaluator identities, and any explicitly authorized live evidence. The tests
for this contract use fictional declarations only; no training, generated-code
execution, model request or benchmark was performed.
