# Archive event replay

Engineering preview. `libreevolve.core.archive_event_replay` rebuilds a run's
archive state from its saved `archive_events.jsonl` and `history.jsonl` and
checks that the rebuilt state matches what the run recorded. It is a
read-only library API; there is no CLI command for it. The summary in
[run artifacts](run-artifacts.md#archive-event-replay) stays authoritative for
the artifact contract.

## What it checks

`ProgramDatabase` writes one `libreevolve.archive_event.v1` row for each
admission decision and each migration placement. Replay:

1. validates every row against the frozen row shapes before building any
   model;
2. re-admits each admission row that reached the archive from its checked
   `history.jsonl` program snapshot, into a fresh `IslandModel`, and requires
   the replayed outcome (island, cell, descriptors, retention flags) to equal
   the saved one;
3. re-runs each migration round with the configured topology and requires the
   same placements;
4. optionally checks a producer **admission-stream commitment**, which proves
   the admission rows are complete and unaltered;
5. optionally compares the final state with the saved
   `IslandModel.state_snapshot()`.

## API

```python
from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine

report = ArchiveEventReplayEngine(config).replay_run_dir(run_dir)
assert report["status"] == "verified"
```

`replay_run_dir()` reads `runtime.history.archive_state` and
`runtime.history.archive_admission_stream_commitment` from the run's
`manifest.json`. Lower-level entry points:

- `ArchiveEventReplayEngine.replay(records, programs_by_id, *,
  expected_state=None, admission_stream_commitment=None)` and
  `replay_paths(event_path, history_path, **kwargs)`;
- `replay_archive_events(records, programs_by_id, config, ...)`;
- `load_archive_event_records(path)` and
  `load_history_program_snapshots(path)`, strict readers that never repair a
  torn tail;
- `validate_archive_event_stream(records)`;
- `build_admission_stream_commitment(records)`,
  `check_admission_stream_commitment(records, commitment)` and
  `validate_admission_stream_commitment(commitment)`.

The report (schema `libreevolve.archive_event_replay.v1`) has `status`
`verified` only when both an expected state and a commitment were supplied and
matched. Otherwise it is `diagnostic`, which does not certify completeness.

## The commitment

The commitment has schema
`libreevolve.archive_admission_stream_commitment.v1` and fields `schema`,
`complete`, `count`, `first_sequence`, `last_sequence` and `sha256` (a SHA-256
over the canonical newline-terminated admission rows). The run writes it into
`manifest.json` when the runtime record is finalized, whether the run
completed or aborted. `build_admission_stream_commitment()` exists for
producers and test fixtures. A digest computed from a possibly truncated
stream is not evidence of completeness, which is why verification compares the
stream with the commitment the producer saved.

## Errors

Failures raise `ArchiveEventReplayError` or its subclass
`ArchiveEventReplayMismatchError`, with a bounded `code`, `event_index` and
`details` that never include candidate source. Codes include
`invalid_event_stream`, `invalid_event_row`, `invalid_event_order`,
`missing_program_snapshot`, `admission_outcome_mismatch`, `descriptor_drift`,
`migration_outcome_mismatch`, `missing_migration_round`,
`admission_stream_mismatch`, `invalid_admission_stream_commitment` and
`archive_state_mismatch`.

## Where it is used

- `ProgramDatabase.replay_archive_events()` replays the database's own
  streams against its live state.
- `libreevolve/core/runtime_restore.py` requires a `verified` replay before
  planning a restore. The CLI reaches it only through the opt-in
  `libreevolve resume --restore-runtime-from-manifest`.
- Plain `libreevolve resume` does not replay the archive; it restores state
  from the controller checkpoint. See
  [CLI run, resume and export](cli-run-resume-export.md#resume).

## Limits

Replay never writes, repairs or renames run files, never mutates
caller-owned `Program` objects, makes no model requests and starts no
subprocesses. It does not restore a live `ProgramDatabase`, pending evaluator
or provider work, or RNG state, and it does not re-run `evolve()`. Rejections
that happen before the archive are counted as unverified unless a history
snapshot exists. A coherent rewrite of every saved file, commitment included,
cannot be detected without a trusted external record.

Related helpers: `libreevolve.tools.ordered_archive_replay` is an abstract
contract demonstration (see
[ordered archive replay](ordered-archive-replay-contract.md)), and
`libreevolve.core.replay_audit` compares two saved runs.
