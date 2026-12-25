# CLI: run options, resume and verified export (engineering preview)

`python3 -m libreevolve run PROBLEM_DIR` layers settings as
`config.yaml < --config profile < --backend/--backends < explicit flags`.
An omitted flag leaves the configured value, so a run without the new flags
builds the same `Config` as before.

Search and budget flags map one-to-one to `Config` fields:
`--max-evaluator-seconds`, `--proposals-per-generation`, `--max-llm-seconds`,
`--llm-max-retries`, `--llm-max-call-attempts`, `--llm-fallback/--no-llm-fallback`,
`--llm-max-response-chars`, `--llm-call-history-max`, `--llm-call-timeout-sec`,
`--prompt-max-chars`, `--prompt-max-estimated-tokens`, `--explore-ratio`,
`--parent-selection-strategy`, `--inspiration-strategy` and `--mutation-mode`.
`--plugins NAME` (repeatable) enables built-in plugins. `--backends TYPE[:MODEL]`
(repeatable) replaces the backend list and cannot be combined with `--backend`
or `--api-key-env`. There is no token or dollar-cap flag: preview configs refuse
those limits because subscription charges are unknown.

If the run's manifest says the best-artifact export failed or never finished,
`run` exits 1 with `BestArtifactExportStatusError`'s message (a typed
`BestArtifactExportError` with a `reason`).

## Resume

Start a run with `--controller-checkpoint`. After an interruption:

```bash
python3 -m libreevolve resume runs/first --problem PROBLEM_DIR --run-name first-resumed
```

Pass the same config flags as the source run. The resumed run writes to a new
directory; the source is only read. A refusal exits 4 and prints a JSON line
`{"kind": "resume_refused", "code": ...}` first on stderr, for example
`missing_checkpoint`, `source_run_completed`, `resume_same_run_dir` or
`fingerprint_mismatch`. This is a state-continuation resume, not a trace replay.

## Verified export

```bash
python3 -m libreevolve export runs/first exported/
python3 -m libreevolve verify-export --export exported/ --problem PROBLEM_DIR \
  --reference REFERENCE_BUNDLE --entrypoint evaluate --receipt receipt.json
```

`verify-export` runs `libreevolve.export_verification` in a fresh `-I`
interpreter and exits 0 only when the receipt passed. Candidate code runs in
local host subprocesses, which are not a security sandbox.

Both exports are bound to the run's validator boundary (#658). The run's own
`best.py`/`best_workspace` export, `export` and `verify-export` refuse a best
program that is invalid, was not admitted as valid, has no validator
boundary, did not run and pass all its stages, or was scored by a validator
the run manifest does not pin. They also refuse a run whose persisted
validator-boundary evidence is inconsistent. Each refusal carries one typed
reason. A completed export records the optional
`libreevolve.export_validator_boundary_binding.v1` record as
`validator_boundary_binding`. `verify-export` recomputes it from the copied
run records and checks that the problem directory's validator bytes still
match. A mismatch fails with `validator_boundary_mismatch`. The binding shows
that the records agree with each other. It cannot show they were not forged
as a whole.
