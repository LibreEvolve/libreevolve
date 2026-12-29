# Saved engineering-preview results

Each new run uses `runs/<run-name>/`. Existing run artifacts are protected;
choose a fresh name instead of overwriting a run. The [quickstart](alpha-quickstart.md)
is the canonical command source, and [reading results](results.md) explains how
to interpret the records.

## Artifact inventory

| Artifact | Purpose |
| --- | --- |
| `manifest.json` | Configuration, provenance, terminal status and bounded-work accounting. |
| `history.jsonl` | Evaluated candidate workspaces, metrics and admission evidence. |
| `failure_history.jsonl` | Failed or rejected proposals and bounded recent-failure memory. |
| `archive_events.jsonl` | Archive admission and migration events. |
| `controller_budget_events.jsonl` | Ordered evaluation, call, generation and stop counters. |
| `llm_calls.jsonl` | Bounded call and reward records, reported usage and local errors. |
| `prompt_history.jsonl` | Prompt selection and score records. |
| `evaluator_results.jsonl` | Saved evaluator results linked to candidates. |
| `best.py`, `best_workspace/` | Best retained candidate text and workspace. `best.py` is written only for a Python primary file; a non-Python best (for example `solution.c`) is saved only as `best_workspace/<primary_file>`. |
| `evaluator_artifacts/` | Optional bounded evaluator output evidence; see [artifact source identity](artifact-source-identity.md). |
| `*_invalid.jsonl` | Quarantined malformed records; diagnostics, never accepted state. |

The manifest carries schema information and path/hash records. Missing
artifacts, invalid JSON, unsafe paths, inconsistent required policy records or
unfinished exports are not proof of success. Inspection rejects required-state
errors. A forced termination or persistence failure can leave only partial
state.

## Archive event replay

`libreevolve.core.archive_event_replay` rebuilds archive state from
`archive_events.jsonl` and the Program snapshots in `history.jsonl`. It
re-admits each archived candidate into a fresh island model, re-runs each
migration round, and checks that the island, cell, descriptors and retention
flags match the saved rows. `ArchiveEventReplayEngine(config).replay_run_dir(run_dir)`
compares the result with `runtime.history.archive_state`. It also checks
`runtime.history.archive_admission_stream_commitment`: the count, the first and
last `admission_sequence` and a SHA-256 over the admission rows, which
`ProgramDatabase` records as it writes them. The status is `verified` only when
both match. Missing manifest files or absent optional evidence yield a diagnostic
result. Duplicate JSON object names and non-object manifest, runtime or history
containers raise `ArchiveEventReplayError` with code `manifest_unreadable`.
Descriptor drift, a changed outcome, a missing migration round or a
truncated or edited admission stream raises `ArchiveEventReplayMismatchError`.

Migration rounds follow `config.migration_topology`: `ring` (the default,
island `i` sends to `(i + 1) % n`), `star` (island 0 is the hub), `hypercube`
(one-bit neighbours; with a non-power-of-two island count, neighbours whose id
is `>= n` are dropped), or `all_to_all`. A round runs every
`migration_interval` generations. When `migration_stagnation_generations` is
`N > 0`, a round also runs once any island's best program has gone `N`
generations without improving. Each migration row records `source_island`,
`target_island` and `program_id` in the unchanged `archive_event.v1` shape.
Replay re-runs every round with the configured topology, and a different
topology is reported as a mismatch. The rows carry no generation, so replay
checks what a stagnation round placed, not when it fired.

Replay never writes or repairs run files. Candidates rejected before the
archive are not always in `history.jsonl`, so their rejection reason is
re-derived only when a snapshot exists. Replay cannot start from a database
that was restored from an archive state snapshot.

## Async evaluation window and plugin hooks

With `async_candidate_evaluation: true` and `async_generation_window: 1`, each
generation's evaluator calls run on `async_evaluator_workers` local threads
while later proposals are prepared. Everything that changes shared run state
stays on the main thread in submission order: evaluation and budget records,
cache entries, archive admission, failure logs and rewards. A candidate
identical to one still being evaluated waits and is then served from the
evaluation cache, as it would be in a serial run. Later proposals of a
generation pick their parents before that generation's earlier candidates are
admitted. Work in flight never overshoots `max_evaluations`. Detailed evaluator
budgets (evaluator seconds, subprocess attempts and the like) cannot be
reserved before an evaluation runs, so with any of them set the loop stays
serial and records `enabled: false` with the reason. Candidates record
`metadata.proposal_batch.policy = "async_evaluation_window"`, and the manifest
adds `runtime.async_evaluation_window` (`libreevolve.async_evaluation_window.v1`)
with the coordinator's completion and admission order. Archive event replay
verifies these runs like serial ones. A larger `async_generation_window` uses
cross-generation lookahead instead (`runtime.controller_telemetry`). Both
dispatch evaluations through `AsyncCandidateEvaluationController`, so their
records gain an additive `async_candidate_evaluation_controller` block: the
controller report (`libreevolve.async_candidate_evaluation_controller.v1`,
with interval-overlap telemetry and its validation result) and an exactly-once
dispatch ledger (`libreevolve.async_evaluation_dispatch_ledger.v1`). The ledger
puts every dispatched candidate in one disposition. Evaluated, failed and
timed-out attempts are charged. Work cancelled after it started is charged as
uncertain, and cancelled or unresolved work that never started is not charged.
Restore checks the displayed totals, segment counts and accounting combinations
against the dispositions. The ledger is a record:
`RunBudget` still charges only released evaluations. LLM calls stay serial, and `async_llm_sampling` is not used by the loop yet. The workers
are local threads, not a sandbox.

Python callers can pass `evolve(problem, config, plugins=[...])` with
`PluginBase` instances. Hooks run on the main thread. `on_prompt_build` text
fills the prompt's extra-context slot and is recorded per candidate as
`metadata.plugin_context` (digests, not text). The score that
`on_candidate_evaluated` returns feeds only the prompt reward
(`metadata.plugin_scores`). Archive admission always uses the evaluator's
fitness, and a hook that changes the fitness, metrics or evaluation aborts the
run. `runtime.plugins` records plugin provenance and the plugins'
`run_artifacts_metadata()`. Runs without these options write none of these
fields.

## Controller checkpoints and resume

Python callers can pass `evolve(problem, config, controller_checkpoint=True)`.
At the start of every generation, after the previous generation's candidates
are all admitted, the run writes `checkpoints/controller_checkpoint.json`
atomically. It is a `libreevolve.controller_checkpoint.v2` record (see
`core/controller_checkpoint.py`) whose journal lists each seed and each
proposal step with its evaluation result, or its status when the step never
reached the evaluator (`llm_mutation_failed`, `prompt_guard_blocked`). It also
holds the run RNG state, the budget snapshot and counters, and the LLM scheduler
state. Its fingerprint (`libreevolve.evolve_resume_fingerprint.v1`) covers every
config field except `log_dir`, `problem_name`, `run_id` and
`run_collision_policy`, plus the seed workspaces and the evaluator contract.
The manifest adds `runtime.evolve_controller_checkpoint`
(`libreevolve.evolve_controller_checkpoint.v1`). `checkpoints/` is not a
registered run artifact, so the run manifest format is unchanged.

`load_evolve_resume_bundle(run_dir)` loads that checkpoint and checks it
against the run's `history.jsonl` and `failure_history.jsonl`. Every journaled
program must be in the history with the same workspace, parent, fitness and
validity. A missing, corrupt or mismatched checkpoint raises the
`ControllerCheckpoint*Error` types, and a disagreeing history raises
`EvolveResumeError`. Nothing is written. Then
`evolve(problem, config, resume_from=bundle)` continues the run in the config's
run directory, which must be new:

- Restored programs are re-admitted in journal order, so the new run's
  `archive_events.jsonl` and `history.jsonl` replay on their own.
- Results already computed come back through the evaluation cache and are not
  re-evaluated.
- Adaptive mutation's recent failures are reloaded.
- The RNG, budget counters (with the prior wall clock) and LLM scheduler come
  back through `restore_run_state_from_controller_checkpoint`.
- A config, seed or evaluator change is refused before any file is written.

`runtime.evolve_resume` (`libreevolve.evolve_resume.v1`) records what was
restored and lists what starts fresh: prompt-bandit statistics, prompt-sampler
child observations, LLM reward history, the failure stream (earlier failures
stay in the source run), and plugin state. With those defaults (one prompt
variant, one backend, no plugins), the offline tests show that a resumed run
reproduces the uninterrupted run's programs and scores. This is state
continuation, not a replay of provider outputs, and a fresh model call can
answer differently. Checkpoints and resume refuse cross-generation lookahead
(`async_generation_window` above one), the meta-prompt controller, and parent
strategies other than `mixed`, `explore` and `exploit`. A run whose manifest
says `completed` (including a budget stop) is refused with
`source_run_completed`, because resuming it could only repeat finished work.

Results from mid-generation are not checkpointed: a resumed run restarts the
interrupted generation. To keep the limits across a crash, a checkpointing run
appends and `fsync`s a row to `checkpoints/evolve_dispatch_intents.jsonl`
(`libreevolve.evolve_dispatch_intent.v1`) *before* each mutation request
(its worst-case call attempts) and each evaluator dispatch. The file is
emptied after every checkpoint write. A resume charges every row as
uncertain work (`runtime.evolve_resume.uncertain_charges`) on top of the
checkpoint's counters. Work that the crash cut off, finished without flushing,
or never sent is therefore counted at least once. Offline tests show the
physical LLM requests and evaluations across both segments stay within
`max_llm_calls`, `max_llm_provider_attempts` and `max_evaluations`. Tokens,
cost, LLM seconds and the detailed evaluator budgets of uncertain work are not
known, so they are not charged.

Migration rounds are replayed during the restore at the same points as in the
original run (`migrate()` is deterministic given the archive), so the
resumed run's archive matches the original's. With an `LLMEnsemble`, the
scheduler state (its `scheduler_state` property) is checkpointed and restored.
`runtime.evolve_resume` lists a surface as restored only when something was
actually restored.

## Optional duplicate-work cache

Python callers can pass `evolve(problem, config, duplicate_cache=...)` with a
`libreevolve.population.dedup_cache.DuplicateWorkCache`. The cache is one strict
JSONL file that you choose, outside `runs/`, shared by runs on the same host
under the strict JSONL lock. It keeps at most `max_entries` entries and quarantines
torn lines in a sibling `*_invalid.jsonl`. Python files are fingerprinted by a
normalized `ast` dump (comments, whitespace and quote style ignored). Candidate
code is parsed, never imported or run.

A stored valid result replays only when the evaluator contract hash and the
run's validator boundary match. By default replay also needs byte-identical
workspaces; `replay_match="ast"` lets AST-equal workspaces replay too. Replayed
candidates record `evaluation_cache.cache_scope = "durable_duplicate_work"` and
use no evaluator budget. Every generated candidate records
`metadata.duplicate_work`. A nonzero `lazy_duplicate_penalty` is subtracted from
the backend reward (floored at zero) and the prompt reward of a repeat only.
Replay assumes a deterministic evaluator. It is not fresh evidence, and export
still evaluates candidates again.

## Failure memory index

`libreevolve.population.failure_memory.FailureMemory` rebuilds a bounded index
from `failure_history.jsonl` (`FailureMemory.from_failure_history`) and is kept
current by `ProgramDatabase.failure_memory`. Entries cluster by error category
(`diff`, `compile`, `timeout`, `invariant`, `runtime`, `invalid`, `other`), a
normalized exception signature and the changed files. `query()` returns
deduplicated top-k reminders ranked by deterministic lexical overlap with the
parent workspace, or by an injected embedder; LibreEvolve does not call an
embedding model itself. `PromptSampler.build(..., failure_memory=...)` appends
the reminders to the recent-failures section. `export_state()` and
`import_state()` carry `libreevolve.failure_memory.v1` snapshots across runs;
text is redacted and prompt-injection markers are neutralised on add, export
and import, and the entry bound is enforced after every merge. The optimization
loop does not pass a failure memory to the prompt yet.

## Candidate workspace retention

With `retain_candidate_workspaces: true`, every logged candidate also gets a
digest-verified copy under `candidate_workspaces/<program_id>/`.
`workspace_retention_policy` decides what
`ProgramDatabase.collect_workspace_garbage()` may prune from that store:

| Policy | Store copies kept |
| --- | --- |
| `all` (default) | Every candidate. Nothing is pruned. |
| `elites_and_ancestors` | Archive elites, Pareto frontier members, the best program, pins and all their lineage ancestors. |
| `elites_only` | Archive elites, Pareto frontier members, the best program and pins. |

Pins are always kept: sampling-decision parents and candidate pools (replay
inputs), every program an admission ledger passed in `ledger_paths`
references, and any `extra_pinned_ids`. A missing or malformed ledger, history
or journal stops collection rather than being guessed around. Entries that
`history.jsonl` does not index, and anything that is or contains a link, are
kept and reported. Links are never followed.

Collection only deletes inside `candidate_workspaces/`. `history.jsonl`, the
other JSONL streams (including `failure_history.jsonl`, which failure memory
rebuilds from), failure-memory snapshot files, `best.py` and `best_workspace/`
are never touched; a non-candidate file placed inside the store is kept and
reported as unrecognized. As a result, `libreevolve show` and best-workspace export are unchanged, and
`rebuild_candidate_workspace_from_history()` restores any pruned copy from its
history record. `dry_run=True` reports what would be deleted and changes
nothing. Deletion is mark-then-sweep through
`candidate_workspaces/.gc_journal.jsonl`; after a crash the next collection
finishes the sweep, restoring any victim that has become reachable since.
Disk savings come only from the store copies; this is not a bound on the
JSONL streams.

## Causal lineage of reused evaluations

An identical workspace is evaluated once per run. This needs no opt-in: the
in-run evaluation cache does it, and the durable cache above extends it across
runs. Every generated candidate whose result was replayed from either cache
records `metadata.duplicate_work_lineage`
(`libreevolve.duplicate_work_lineage.v1`). The record has two parts:

- `attempt` is the candidate's own causal provenance: run, program id, parent,
  lineage, generation, prompt program, backend and a SHA-256 of the mutation
  text.
- `original_evaluation` is the evaluation it reused: cache scope and match,
  cache key, evaluator contract hash, stored workspace hash, and the source
  run, program, generation and candidate type.

The source's parent and lineage are resolved from the current run's history.
A durable hit from another run records `lineage_status = "not_in_run_history"`
and leaves them `null`; the source run's `history.jsonl` holds that program.
Candidate ids are deterministic, so a cross-run source can share the attempt's
program id. Compare `(run_id, program_id)` pairs to tell them apart.
`ProgramDatabase.reused_evaluation_attempts(program_id)` lists the attempts in
a run that reused one evaluation. Candidates evaluated themselves, and
proposals with a diff error, carry no lineage record. No cache record format
changes.

## Proposal lineage

Every program that `ProgramDatabase.log()` writes to `history.jsonl` carries
`metadata.proposal_lineage` (`libreevolve.proposal_lineage.v1`). The record
normalizes evidence the loop already captured for the proposal:

- `parent_id`, `ancestor_ids`, `root_seed_id`, and the seed's pinned workspace
  digest (`seed_digest`, on seed rows);
- `inspirations`: the sampled inspiration ids in sampled order, each with its
  `order`, `role` and whether the prompt rendered it;
- `calls`: one entry per LLM call, with its `llm_calls.jsonl` id, backend,
  model id, model lane (#631 classification), scheduler strategy, status and
  request digest (`prompt_sha256`); `llm_call_ids` lists the ids;
- `prompt_program_id`, `prompt_sha256` and `template_selection`, which holds
  the mutation instruction variant and any declared prompt alternative
  choices that were recorded.

The key sits inside `metadata`, so the frozen `libreevolve.history.program.v1`
field set does not change. Runs saved without it still load:
`libreevolve.core.proposal_lineage.read_run_lineage(run_dir)` derives the same
record from the underlying metadata and marks it `source = "derived"`. Its
`RunLineage` answers `get`, `ancestry`, `children`, `inspired` and
`chain_record` queries, and `check()` reports programs whose lineage is
incomplete or disagrees with `history.jsonl` or `llm_calls.jsonl`.
The reader rejects duplicate JSON object names in either stream and repeated
call IDs among call rows; reward rows do not enter the call lookup. Malformed
JSON and invalid UTF-8 report the stream name and physical line number.
`show` adds inspirations, models, lanes, prompt program and call ids to its
`Lineage:` line. These checks compare saved records with each other. They do
not show that a remote call happened as logged. LLM failures and prompt-leak
rejections write no program, so they have no lineage record.

### Crossover lineage (optional)

`libreevolve.core.mutation_operators` (#359) holds a CodeEvolve-style
semantic crossover operator. The loop does not call it yet, so current runs
never write these keys. A crossover child records its second parent in the
optional `metadata.secondary_parent_ids` list and the decision in
`metadata.crossover_decision` (`libreevolve.crossover_decision.v1`); a
point-mutation fallback under an enabled policy keeps only the decision, with
a typed `fallback_reason`. Both keys sit inside `metadata`, so the frozen
`libreevolve.history.program.v1` field set does not change, and runs with
`crossover_probability = 0.0` (the default) write byte-identical records.
The phylogeny graph shows the second parent as an `inspiration` edge with role
`secondary_parent` once the loop records it as an inspiration.

### Phylogeny graph and stepping stones

`libreevolve.population.lineage.read_phylogeny(run_dir)` rebuilds the run's
ancestry DAG from `history.jsonl` (and `failures.jsonl`, when present) alone.
Edges are `parent` or `inspiration` links, the latter with their sampled
role and order; nodes carry generation, fitness, validity, models and lanes.
`PhylogenyGraph` answers ancestors and descendants (over parent edges, or
parent and inspiration edges together), `path_to_root`, `depth`,
`most_recent_common_ancestor`, `branching_statistics` and `subtree_summary`.
Building it checks that every parent and inspiration exists and that the
graph has no cycle. Old runs without lineage records load through the
derived view. `ProgramDatabase.phylogeny_graph()` builds the same graph from
the programs in memory, deriving lineage for copies that carry no stored record.

`libreevolve.population.stepping_stones` adds an opt-in policy
(`libreevolve.stepping_stone_policy.v1`, off by default) that resurfaces older
programs whose descendants later improved by at least `min_improvement`,
even when their own score was low. It is seeded, and its state round-trips
through `libreevolve.stepping_stone_state.v1` snapshots. Invalid programs,
gate rejections, logged failures and ids the candidate-status policy keeps
out of sampling are never resurfaced unless the policy sets `allow_invalid`.
The ineligible ids are never resurfaced even then. `ProgramDatabase.resurface_stepping_stones()`
is the database seam. The loop does not call it yet, so default selection is
unchanged. Nothing here writes a new run artifact.

## Prompt guard records

A `failure_history.jsonl` row, and the candidate's `metadata` in
`history.jsonl`, can carry an optional `prompt_guard` object
(`policy: libreevolve.prompt_guard.v1`):

- `guard: holdout_leak`, `action: blocked`: the assembled prompt would have
  exposed held-out evidence, so it was not dispatched. The row has
  `error` and `diff_error` set to `prompt_holdout_leak`, and no prompt text.
- `guard: example_copy`: the mutation introduced a verbatim or renamed copy
  of an illustrative prompt example (the built-in SEARCH/REPLACE sample or a
  `prompt_guard_examples` entry). `prompt_example_guard_mode: warn` (the
  default) records `action: warned` and keeps evaluating. `reject` records
  `action: rejected` and fails the candidate with
  `diff_error: prompt_example_copy`. `off` disables the check.

Findings list a typed `reason`, a `ref` (an example id or a SHA-256 prefix,
never held-out text) and, for example copies, the candidate file.

## Inspection and reporting

`libreevolve show RUN` inspects the saved run. Modern runs report manifest
status and archive-retained selection. Legacy history-only data may be shown as
such; it is not a completed or verified preview run.

`libreevolve alpha report RUN --output result.html` builds a fresh local report.
The command reevaluates the baseline and the on-disk
`RUN/best_workspace/seed.py` candidate in timed local subprocesses, then writes
escaped HTML without a provider request. It has no history/workspace source
selector; missing or corrupt workspace state is reported rather than replaced
with history. Candidate execution has host access and is not a security
sandbox. Rendering HTML is not the same as approving arbitrary candidate
source.

The output path must be a new `.html` file and an existing file or symlink is
rejected. Review run status, validity, training quality, held-out quality,
retention, source identity and usage separately.

## Deterministic ids and replay audit

Seeded runs give every program a content-addressed id:
`candidate-seed-<index>-<digest>` for seeds and
`candidate-gen-<generation>-<loop index>-p<proposal>-<digest>` for generated
candidates. Each digest is the first 16 hex characters of a SHA-256 over the
candidate's workspace and, for generated candidates, its parent, prompt and
mutation text. Seed prompts use `prompt-seed-<index>-<template digest>`.
Two runs with the same problem, configuration, seed and LLM responses
therefore write the same program ids, prompt ids, lineage and archive events.
Runs saved with random UUID4 hex ids still load. The audit classifies those ids
as `legacy_uuid4_hex`.

`libreevolve.core.replay_audit.audit_replay_pair(LEFT, RIGHT)` compares two
saved runs offline and read-only. JSON artifacts with duplicate object names
or non-finite numbers (including overflowing exponents) are reported as
unreadable before any fields are removed. The same rule applies to the
identifier audit's input streams. The pair audit removes the declared volatile fields
before it compares anything: wall-clock timestamps, measured durations,
`run_id` and the manifest's per-artifact `bytes`/`sha256`. Limits such as
`max_runtime_seconds` are still compared. Every other difference becomes a typed
finding with a JSON path. `identity_drift`, `content_drift`,
`record_count_drift`, `bytes_drift` and `digest_mismatch` are errors.
`environment_drift` (hashes of absolute problem or log paths) is a warning.
Prompts embed some of those hashes, so runs from different directories can
still show prompt `content_drift`. `audit_run_identifiers(RUN)` classifies one
run's ids and checks parent and prompt references. A clean audit shows that
the recorded artifacts agree. It is not fresh evidence of candidate quality.

## Verified export

`libreevolve alpha export RUN DESTINATION` independently evaluates the selected
single-file candidate in a fresh local subprocess. The new directory contains
`solution.py` and `verification.json`, including the exact candidate SHA-256,
fresh training and held-out results, source-selection evidence and the source
run status. Existing destinations are not overwritten.

If `best_workspace/` differs from saved history, export requires an explicit
`--source workspace` or `--source history`; these selectors belong to export,
not report. A manually edited candidate does not inherit historical identity.
Validation failure must not be bypassed by editing saved metadata.

## Cancellation, usage and privacy

Ctrl+C attempts to preserve an aborted manifest and best-so-far artifacts before
re-raising cancellation. Secondary persistence errors must not mask the original
interruption. Local process cleanup does not prove remote provider cancellation.

Subscription charges and quota may be unknown; missing usage is not zero cost.
Each `ok` or `error` row in `llm_calls.jsonl` carries a
`usage_provenance` record (`libreevolve.llm_usage_provenance.v1`) that labels
tokens and cost as `provider_reported`, `locally_estimated` (with the
estimator or configured price-table version) or `unknown`. Estimates never
replace the provider `usage` field. The manifest's provider diagnostics carry
a `usage_provenance` summary with separate totals per basis and a
`budget_enforcement_basis`: runtime budgets charge only provider-reported
`total_tokens` and configured-rate cost estimates derived from them, so
estimated or unknown usage is reported but not charged, and remote billing
stays `unknown` with no guaranteed cap.
Local subprocesses are not a security sandbox. Treat source, logs and HTML as
local research data: redaction reduces accidental exposure but is not a
guarantee that arbitrary candidate source is safe to publish.

## Single-run sample efficiency

`libreevolve.tools.sample_efficiency.analyze_run(run_dir, threshold=...)` reads
one saved run and returns a JSON-safe dictionary. It does not change the run or
write a manifest. The curve begins at sample zero with the best valid finite
seed score. Each later point is the best valid finite score observed through a
logical mutation sample. Provider attempts whose `attempt_index` resets to zero
start a sample; subsequent numbered retries belong to that sample. Candidate
outcomes are joined by recorded call IDs, including failure records; generation
numbers and history row positions are not used as joins. Multiple candidates
or samples sharing a link are ambiguous. Missing and ambiguous outcomes remain
unknown, rather than being counted as failed candidates.

AUC sums the post-sample best over each unit interval (right-endpoint steps),
so it is unavailable when an interval's best or an outcome is unknown. A
threshold result distinguishes reached, unreached, unknown and not requested;
the sample count is zero when a seed already reaches it. The valid, admitted and
retained ratios each divide by all logical mutation samples, including failed
model calls. Each ratio includes its known count and is unavailable when its
denominator is zero or the relevant outcomes are incomplete. Retention means
`elite_retained` at admission, not final archive membership.

The optional timing result uses a complete async controller's own task
intervals. Evaluator seconds are the sum of interval lengths and wall seconds
are the span from the earliest start to the latest finish, including gaps;
their quotient is effective parallelism for exactly those dispatches, not a
whole-run speedup or a comparison to a measured serial run. Missing, truncated,
unfinished or inconsistent interval evidence leaves timing unknown. Saved
histories alone generally cannot provide matching wall-clock intervals.
