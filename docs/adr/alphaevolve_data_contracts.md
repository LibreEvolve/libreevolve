# ADR: Frozen cross-tier data contracts

Status: accepted (engineering preview)

## Context

LibreEvolve records pass between four tiers: the **candidate** tier
(programs, seeds, build inputs), the **evaluator** tier (`evaluate()` results),
the **archive** tier (ProgramDatabase admission and the run manifest), and the
**event** streams (the versioned JSONL artifacts under `runs/`). Each format
already has a version identifier such as `libreevolve.evaluate_io.v1` or
`finite_raw_objective_vector_v1`. Until now, nothing stopped a field from
being added, removed, renamed or retyped while the identifier stayed the same.
Saved runs, report readers and restore loaders depend on that identifier.

## Decision

`tests/core/test_cross_tier_contracts.py` freezes a fingerprint for each
contract below. The fingerprint comes from the runtime code that builds or
validates the record, run on fictional fixtures. It holds field names, JSON
value types and the closed vocabularies (reason codes, event kinds,
directions). It never holds record values.

| Interface | Version identifier | Fingerprint source |
|---|---|---|
| candidate | `libreevolve.history.program.v1` | `Program` dataclass fields and the history record that `ProgramDatabase` writes |
| candidate | `finite_raw_objective_vector_v1` | `ObjectiveScoreVector.to_record()` record and its objective entry |
| candidate | `libreevolve.candidate_build_inputs.v1` | top-level, toolchain and per-lock-schema field sets |
| candidate | `libreevolve.seed_validation_report.v1` | `SeedValidationReport.to_record()`, the seed pin and seed records, codes and policies |
| evaluator | `libreevolve.evaluate_io.v1` | contract rejection reasons, `EvaluationResult.to_dict()` and the stage and accounting fields |
| evaluator | `libreevolve.evaluator_result.v1` | the `evaluator_results.jsonl` row |
| archive | `libreevolve.archive_event.v1` | the admission event row in `archive_events.jsonl` |
| archive | `libreevolve.run_manifest.v1` | `run_artifact_schema()`: artifact names, non-JSONL policy fields and a canonical SHA-256 of the whole schema |
| events | `libreevolve.versioned_record_envelope` | the `schema_version`/`record_schema` envelope, the JSONL record-family map and the quarantine stream map |
| events | `libreevolve.controller_budget_event.v1` | event kinds, the state schema, and the limit and consumed-counter fields |

The envelope entry has no version suffix of its own. It is pinned by
`ARTIFACT_SCHEMA_VERSION` (currently `1`) and by its frozen
`schema_version` value.

### Drift policy

`contract_drift(frozen, current)` reports:

- `unversioned_breaking_drift`: the fingerprint changed but the version
  identifier did not.
- `unfrozen_version`: a version identifier is produced but has no frozen
  entry.
- `frozen_version_missing`: a frozen identifier is no longer produced and is
  not marked `retired`.
- `retired_version_reused`: a retired identifier is produced again.
- `interface_changed`: a contract moved to a different tier.

Any reported issue fails the suite. Every change to a fingerprint counts as
breaking, additive fields included, because readers of saved runs check
record fields strictly.

### Changing a contract

1. Give the record a new identifier, for example `...archive_event.v2`, and
   keep readers for the old one where saved runs still need them.
2. Add the new fingerprint to `FROZEN_CONTRACTS`. Mark the old entry
   `"retired": True` and do not delete it.
3. Note the change in [run artifacts](../run-artifacts.md) when a run
   artifact is affected.

Never edit a fingerprint in place to make the suite pass.

## Consequences

- The suite runs offline. It makes no model requests and starts no evaluator
  subprocesses.
- The contract tests read a few private helpers, such as the
  history-record and admission-event builders, so the fingerprints match what
  is actually written. A refactor that renames those helpers must update the
  test, but it must not change a fingerprint.
- The fingerprint fixtures cover only the fields that the fictional fixtures
  fill in. Optional fields that are written only in some cases, such as
  `static_files` or admission `objective_scores`, are not frozen yet.
- This ADR freezes record shape only. It makes no claim about evaluator
  correctness, sandboxing, or external usability.

Verify with:

```bash
pytest tests/core/test_cross_tier_contracts.py --tb=short
```
