# Run artifact completeness

Engineering preview. When a run finishes or aborts, `evolve()` adds a
`run_artifact_bundle_report` to `manifest.json` under `runtime`. The report
says which artifact streams were written and whether the quarantine and
non-JSONL artifact checks passed. It is an inventory, not a certificate:
`claim_ready` is always `false`. The full artifact list is in
[run artifacts](run-artifacts.md).

## Artifact names

`libreevolve.core.artifact_schema.RUN_ARTIFACT_NAMES` is the closed set of
names a run may write:

- accepted JSONL streams: `history.jsonl`, `failure_history.jsonl`,
  `archive_events.jsonl`, `controller_budget_events.jsonl`, `llm_calls.jsonl`,
  `prompt_history.jsonl` and `evaluator_results.jsonl`;
- a quarantine stream for each accepted stream except `evaluator_results`,
  for example `history_invalid.jsonl`, plus `manifest_invalid.jsonl`;
- `manifest.json`, `best.py`, `best_workspace` and `evaluator_artifacts`.

A stream that received no rows may be absent. The manifest's artifact pointers
record, for each name, whether it exists and whether it is a file, directory
or link.

## The bundle report

The report has schema `libreevolve.run_artifact_bundle_report.v1`. Its main
fields:

| Field | Meaning |
|---|---|
| `accepted_streams`, `accepted_stream_count` | Accepted JSONL streams whose pointer says `present` |
| `quarantine_streams`, `quarantine_stream_count`, `quarantine_record_count` | Quarantine streams found and their row counts |
| `quarantine_validation_ok` | Result of `validate_quarantine_artifact_policy_manifest()` |
| `non_jsonl_validation_ok` | Result of `validate_non_jsonl_artifact_policy_manifest()` |
| `issue_codes` | Sorted issue codes from both checks |
| `accepted_state_boundary` | Quarantine rows are diagnostics and are never replayed as state |
| `claim_readiness` | What was checked, and the remaining gaps |
| `promotion_gate` | `passed` or `failed`, from `validate_run_artifact_bundle_report()` |

`claim_readiness.remaining_gap` lists what the report cannot establish:
replay or exclusion of provider output in a resumed trace, replay of pending
controller work, and a certification model for restored runs.

`libreevolve show RUN_DIR` prints a summary of this report and validates it
through `libreevolve.core.run_inspection.validate_manifest_run_artifact_bundle_report()`.
A malformed report makes `show` fail rather than guess.

## What is not covered

- The report counts and checks artifacts. It does not re-run candidates,
  re-verify scores or prove that a stream is complete. Archive completeness
  is checked separately by the admission-stream commitment; see
  [archive event replay](archive-event-replay.md).
- `libreevolve/core/artifact_schema.py` declares record schemas for prompt
  binding and prior-score tables, and `libreevolve/core/prompt_table_export.py`
  provides an atomic JSONL writer. No run writes those tables today.
- A fresh candidate check, not saved metadata, is the authority for export;
  see [CLI run, resume and export](cli-run-resume-export.md#verified-export).
