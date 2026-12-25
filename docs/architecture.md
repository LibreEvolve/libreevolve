# Architecture

Engineering preview. This page maps the modules that a `libreevolve run`
uses on `main`, and marks the modules that exist but are not yet wired into a
run. It describes code structure only. It does not claim live-model results or
parity with the AlphaEvolve paper (arXiv:2506.13131).

## Top-level flow

```text
libreevolve run PROBLEM_DIR
  -> libreevolve/cli.py            build Config, preflight, prepare run dir
  -> libreevolve.problems.loader   load_problem(): seeds, metrics, stages
  -> libreevolve.core.loop         evolve(problem, config, ...)
       seeds -> CascadeEvaluator -> ProgramDatabase.admit()
       repeat until a budget or stop condition:
         ProgramDatabase.sample()     pick a parent and inspirations
         PromptSampler.build()        render the mutation prompt
         LLMEnsemble (bounded)        ask one backend for a change
         apply diff / full rewrite    build the child workspace
         CascadeEvaluator             run the evaluation stages
         ProgramDatabase.admit()      MAP-Elites / island retention
  -> manifest.json, history.jsonl, best_workspace/, ...
```

## Modules a run uses

| Concern | Module | Notes |
|---|---|---|
| CLI | `libreevolve/cli.py`, `libreevolve/alpha.py` | Click commands; see [CLI run, resume and export](cli-run-resume-export.md) |
| Config | `libreevolve/core/config.py`, `libreevolve/core/config_profiles.py` | `Config` dataclass and layering; see [configuration](configuration.md) |
| Problem loading | `libreevolve/problems/loader.py` | See [problem format](problem-format.md) |
| Coordinator | `libreevolve/core/loop.py` | `evolve()`; orders archive and accounting mutations |
| Budgets | `libreevolve/core/budget.py` | `RunBudget`: generation, evaluation, LLM-call, provider-attempt and runtime limits |
| Prompts | `libreevolve/core/prompt.py` | `PromptSampler`; see [prompt budgets](prompt-budgets.md) |
| LLM | `libreevolve/llm/ensemble.py`, `libreevolve/llm/codex_cli.py` | Bounded adapter and backends; see [backends](backends.md) |
| Mutation | `libreevolve/core/diff.py`, `libreevolve/core/candidate.py` | SEARCH/REPLACE diffs, full rewrites, evolve-block checks |
| Evaluation | `libreevolve/core/evaluator.py`, `libreevolve/core/stage_scheduler.py` | `CascadeEvaluator`; see [evaluation cascade](evaluation-cascade.md) |
| Archive | `libreevolve/core/database.py`, `libreevolve/population/islands.py`, `libreevolve/population/map_elites.py` | `ProgramDatabase`, islands, MAP-Elites cells |
| Plugins | `libreevolve/plugins/` | Optional hooks; see [plugins](plugins.md) |
| Checkpoint and resume | `libreevolve/core/evolve_resume.py` | Generation-boundary state continuation |
| Runtime restore | `libreevolve/core/runtime_restore.py` | Opt-in `resume --restore-runtime-from-manifest` checks; see below |
| Momentum backtracking | `libreevolve/core/backtracking.py` | Opt-in `momentum_backtracking` config mapping; see below |
| Reporting and export | `libreevolve/alpha_report.py`, `libreevolve/export_verification.py` | Fresh-process verification |

## The evolve loop

`evolve(problem, config, *, duplicate_cache=None, consistency_check=None,
plugins=None, controller_checkpoint=False, resume_from=None,
runtime_restore=None, momentum_backtracking=None)` returns the best
`Program`, or `None` when nothing valid was found.

1. **Setup.** Validate the config and plugins, build the run RNG from
   `config.seed` (run-local, not process-global), create the `RunBudget`,
   preflight the evaluator contracts and LLM backends, then build
   `ProgramDatabase`, `CascadeEvaluator` and `PromptSampler`.
2. **Seeds.** Evaluate every seed and admit it with
   `ProgramDatabase.admit(program, threshold=VALID_THRESHOLD)`.
   `VALID_THRESHOLD = 0.0` is a pre-admission eligibility gate. A valid finite
   score at or above zero reaches `admit()`, but MAP-Elites retention can still
   reject it with `reason="not_improving_cell"`. Admission and
   `sampling_eligible` are distinct.
3. **Proposals.** Each step checks the budget, samples a parent
   (`parent_selection_strategy`), chooses the mutation mode
   (`mutation_mode`), builds the prompt with any plugin context, calls the LLM
   through the budgeted adapter, applies the change, runs novelty and
   example-copy guards, evaluates the child and admits it. Generations hold
   `proposals_per_generation` proposals; islands migrate every
   `migration_interval` generations.
4. **Finish.** Write the completed runtime record into `manifest.json` and
   export `best_workspace/`.
5. **Cancellation and errors.** Any exception, including `KeyboardInterrupt`,
   cancels pending work, writes an aborted runtime record, and re-raises the
   original exception even when saving partial state fails. The CLI maps
   Ctrl+C to exit code 130.

With `async_candidate_evaluation: true`, evaluation runs through
`libreevolve/core/evaluation_window.py`. With `async_generation_window`
above 1, `libreevolve/core/lookahead.py` overlaps generations. Both preserve
the ordered admission of the serial loop.

## Runtime restore on resume

`libreevolve resume --restore-runtime-from-manifest` is opt-in. Before it
loads the resume bundle, the CLI calls `plan_runtime_restore()`. The planner
reads the source manifest strictly and checks the problem hash, metric
schema, backend count, seed and budget limits against the new run. It then
loads the controller checkpoint and requires a `verified` archive event
replay. `evolve(..., resume_from=bundle, runtime_restore=plan)` applies the
plan after the checkpoint state and uncertain work are charged.
`apply_runtime_restore_plan()` raises each consumed budget counter to the
larger of the two sources (a max, not a sum), carries prior wall-clock
segments, and records the result as `runtime.runtime_restore` in the new
manifest. Progress counters are not raised.

Any refusal exits with code 4 and a `runtime_restore.<code>` refusal on
stderr. The new run directory is not kept. Without the flag, `resume` and
`evolve()` behave as before. The replay compares admissions and the
committed event stream, not every history value; the resume bundle's own
checks catch history edits. No crash recovery is claimed beyond the tested
interrupt-and-resume path. See
[CLI run, resume and export](cli-run-resume-export.md#--restore-runtime-from-manifest).

## Momentum backtracking

Set the `momentum_backtracking` config mapping (validated at load by
`MomentumBacktrackingPolicy.from_mapping()`, which refuses unknown keys), or
pass `evolve(..., momentum_backtracking=policy)` from Python; when both are
given they must agree. No CLI flag selects it yet.

```yaml
momentum_backtracking:
  enabled: true
  window: 8
  patience: 4
  min_momentum: 1.0e-6
  action: restore_elite_pool   # or raise_exploration
  cooldown_proposals: 4
```

After archive admission, every
evaluated attempt, seeds included, feeds an EWMA momentum stagnation detector.
When a scope stagnates, the next `cooldown_proposals` parents come
round-robin from an earlier elite pool (`restore_elite_pool`), or are sampled
with a raised explore probability (`raise_exploration`). It changes which
parent a proposal starts from, never a budget charge. It needs the serial
evaluation path, so async candidate evaluation and cross-generation lookahead
are refused. With controller checkpoints, an enabled policy joins the resume
fingerprint, and a resume rebuilds the detector by replaying the journal. Its
state and typed events are written to `runtime.momentum_backtracking` (see
[run artifacts](run-artifacts.md#momentum-backtracking)). `None` or a disabled
policy leaves a run unchanged.

## Built but not wired into a run

These modules exist and have offline tests, but `evolve()` does not use them
today. Treat them as experimental building blocks.

| Module | Status |
|---|---|
| `libreevolve/core/warm_worker.py`, `libreevolve/core/worker_pool.py` | `CascadeEvaluator` accepts a `warm_worker_pool`, but `evolve()` never passes one; loop wiring is pending |
| `libreevolve/core/compute_budget.py` | `CascadeEvaluator` accepts a `resource_budget`, but `evolve()` never passes one; see [compute budget](compute-budget.md) |
| `Config.compute_budget` | Validated and normalized only; see [compute-budget configuration](compute-budget-config.md) |
| `libreevolve/core/async_sampler.py`, `libreevolve/core/async_evaluator.py` | Standalone; not imported by the loop |
| `CheckpointedGenerationController` | Standalone controller in `libreevolve/core/controller_checkpoint.py`; `evolve()` does not use it |
| `libreevolve/core/archive_event_replay.py` | Library API; no CLI command; see [archive event replay](archive-event-replay.md) |
| `install_external_command_policy()` | No caller; see [external command policy](external-command-policy.md) |

`libreevolve/core/restricted_worker.py` is reachable only through a
`candidate_runner` stage that selects the `host_restricted_v1` environment.
Like every local execution path, it is not a security sandbox.

## Population

`libreevolve/population/` holds the archive model: `islands` (`IslandModel`
and migration), `map_elites` (grid cells), `pareto` (front replacement),
`cvt_elites` (evaluator-supplied descriptors), `sampling` (parent selection
and novelty), `candidate_status` (validity, retention and sampling
eligibility), `program` (the `Program` record), and failure-memory and history
helpers. `ProgramDatabase` writes one `archive_events.jsonl` row per admission
decision and migration placement.

## Run artifacts

A run directory holds `manifest.json`, `history.jsonl`,
`failure_history.jsonl`, `archive_events.jsonl`, `llm_calls.jsonl`,
`prompt_history.jsonl`, `evaluator_results.jsonl`, quarantine streams for
malformed rows, and `best_workspace/`. See [run artifacts](run-artifacts.md)
and [run artifact completeness](run-artifact-completeness.md).

## Boundaries

- Candidate and evaluator code run in local host subprocesses. That is not a
  security sandbox. Keep held-out cases outside the editable workspace and out
  of prompts and stopping decisions.
- Subscription charges may be unknown. Stopping a local process does not prove
  that remote billing stopped.
- Offline tests use fake backends. They are not evidence of a live run.
