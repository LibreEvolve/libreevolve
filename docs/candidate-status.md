# Candidate validity, archive retention and sampling eligibility

`ProgramDatabase.admit()` records three separate decisions for every
candidate, each with a reason from a closed vocabulary
(`libreevolve/population/candidate_status.py`):

| Notion | Meaning | Reasons |
|---|---|---|
| validity | evaluator verdict: `is_valid` and a finite fitness | `valid`, `invalid_evaluation`, `non_finite_fitness`, `invalid_fitness_type` |
| archive retention | kept in the island archive, or in the diagnostic store | `archive_cell`, `archive_elite`, `archive_pareto_frontier`, `archive_metric_cell`, `diagnostic_invalid`, `history_only_invalid`, `below_threshold`, `archive_rejected` |
| sampling eligibility | may be chosen as a parent or inspiration | `archive_retained`, `cell_occupant`, `secondary_archive_only`, `not_retained`, `invalid` |

`archive_rejected` keeps the archive's own reason, such as
`not_improving_cell` or `pareto_dominated`, in `admission_reason`. Every
logged program stays in `history.jsonl` whatever its retention, so lineage
and exports always include it.

## Policy

Two config fields declare the policy:

- `invalid_program_retention`: `history_only` (default) keeps invalid
  candidates only in history. `diagnostic` also keeps them in the database's
  diagnostic store (`ProgramDatabase.diagnostic_programs()`) and pins their
  workspaces against garbage collection. They never enter the island archive.
- `sampling_eligibility_scope`: `archive_retained` (default) lets every
  program the island archive retains be sampled. `cell_occupants` samples
  only current MAP-Elites cell occupants. Elite-only, Pareto-frontier-only
  and metric-cell-only programs stay retained, in lineage and in exports,
  but are left out of parent and inspiration pools. Each sampling decision
  then lists them in `sampling_ineligible_program_ids`.

An invalid candidate is never sampling-eligible. No policy value changes
this, and a restored ledger that says otherwise is refused.

The defaults reproduce the behaviour from before this separation exactly.
`tests/population/data/archive_admission_golden.json` pins the admission
events, archive state and parent and inspiration selection sequences that
were captured from `main` before the change.

## Snapshot and restore

`ProgramDatabase.candidate_status_snapshot()` returns a
`libreevolve.candidate_status_ledger.v1` record. Pass it back as the
`candidate_status_snapshot` constructor argument, with
`archive_programs_by_id` to restore the diagnostic programs too. A ledger
written under a different policy is refused.

The frozen `libreevolve.archive_event.v1` admission row and the history
record do not change. The ledger is separate.

## In a run

With a non-default policy, `evolve()` writes `runtime.candidate_status`
(`libreevolve.candidate_status_runtime.v1`) to `manifest.json`: the policy,
reason counts, the diagnostic program ids and the full ledger. The default
policy writes nothing, so default manifests do not change.

A resume re-admits the checkpoint's programs in journal order, which
rebuilds the ledger and the diagnostic store. When the source manifest
holds a ledger, `load_evolve_resume_bundle` validates it (a malformed one
fails with `candidate_status_unreadable`). After the replay, every program
in both ledgers must have the same statuses, or the resume stops with
`candidate_status_mismatch`. That check runs after the replay, so the new
run directory has already been created when it fails.
`runtime.evolve_resume.candidate_status_replay` reports `verified`,
`not_replayed` (admitted after the checkpoint), `unverified` (admitted after
the source manifest was written) and `mismatched` counts. A policy change
cannot reach this check: the resume fingerprint covers both config fields,
so a changed policy is refused before anything is written.
