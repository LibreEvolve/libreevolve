# Roadmap and present/future boundary

This page labels direction separately from what the engineering preview ships.
There is no release schedule implied by these notes.

LibreEvolve is being expanded from its narrow Python bin-packing preview toward
an open-source implementation of the architecture described in the AlphaEvolve
paper (Novikov et al., arXiv:2506.13131, including its appendices; see the
[source record](research/2506.13131/source.md)). The paper describes the
authors' system; nothing on this page claims that LibreEvolve reproduces it,
matches its results or has run its experiments.

## Available today

Every item in this section is implemented and covered by the offline test suite
on `main`.

- CPU-only tiled matmul shape harness: `problems/benchmarks/kernel_shape_matrix.py` checks all output-axis divisibility quadrants and independent contraction tails against an untiled oracle, with poisoned padding and negative controls. It does not validate accelerator execution or performance.
- Source installation from the public checkout.
- A standalone offline single-task gym contract (`ttt/gym_contract.py`) binds
  an injected trusted verifier and run-local seed to each episode, verifies
  the initial program and gates archive insertion on episode-bound results.
  Prompts use caller-supplied training material; this is not a sandbox or a
  training loop and is not connected to inference.
- `ttt/reward_shaping.py` provides `decide_proposal` for ordered parse,
  unchanged, missing-solution and invalid-solution checks before evaluation.
  Callers invoke it separately from `Gym.verify`; `ProposalDecision.accepted`
  distinguishes a valid negative objective from a rejection sentinel.
- Python-only [synthetic hint diagnostics](plugins.md#internal-synthetic-diagnostics)
  with caller-supplied callbacks.
- `core/human_steering.py` reads a bounded JSON snapshot as a standalone
  generation-boundary decision. It validates hints with a caller-provided
  held-out prompt guard and checks known, disjoint lineage IDs; rejected or
  absent snapshots preserve the previous decision. It returns a content digest
  and caller timestamp, and distinguishes repeats from new decisions. The
  loop does not yet poll or apply these decisions or record them in artifacts.
- Bounded Python bin-packing initialization and local offline preflight.
- `tools/budget_estimator.py` provides offline Python budget scenarios using
  caller-supplied role, token, timing and pricing assumptions; subscription
  costs remain unknown. Enabled meta-prompt evolution is rejected because its
  calls are not modeled. CLI support remains planned.
- The documented Codex OAuth `gpt-5.6-luna`/high lane, subject to account
  access and explicit subscription authorization. Built-in backends: `codex`
  (the only lane with documented live evidence), plus the optional
  `anthropic`, `gemini`, `openai` and `ollama` provider adapters, which config
  accepts alone or in an ensemble and which are tested offline only, with fake
  SDKs.
  Bundled example tasks: `bin_packing`, `scheduling_vector_bp`, `circle_packing`,
  `hello_world` (quickstart), `embedded_evaluate_math` (candidate-owned `evaluate`),
  `kernel_tiling` (CPU-only modeled efficiency toy), `matrix_multiplication`, `matrix_4x4_complex` (4x4 complex, target <= 48 multiplications),
  `quantum_syndrome_decoder` (simulated Pauli noise with ideal Z checks),
  `workspace_math` (multi-file package seed with JSON and immutable binary assets),
  `geospatial_downscaling` (synthetic precipitation with block-mean conservation),
  `sorting` (quickstart), `sorting_network_8`, `sorting_network_9`, `graceful_labeling`,
  `latin_squares_mols` (public Latin square constructions), and the `candidate_runner` examples
  `candidate_runner_expression` (host expression DSL), `candidate_runner_c`
  (host C compiler, sha256-pinned `toolchain.lock`) and
  `candidate_runner_python_oci` (pre-pulled digest-pinned rootless OCI image,
  `--pull=never`, `--network=none`, live check gated by `LIBREEVOLVE_RUN_OCI_FIXTURE=1`).
- The [`symbolic_regression`](../libreevolve/problems/examples/symbolic_regression/README.md)
  toy task fits a polynomial from nine samples and reports extrapolation separately.
- `consistent_hashing_lb` is a standalone synthetic simulator for weighted shard
  routing. It measures p99 load imbalance and key remapping as nodes join or
  leave. CLI registration and held-out evaluation remain planned.
- The offline `sums_differences` example (C6) includes an editable Python seed
  and an independent verifier for finite sets of nonnegative integers.
- `erdos_szekeres_points`: standalone bounded exact lattice polygon verifier, not a registered benchmark or search task.
- The `unit_distance_graph` standalone verifier checks approximate finite
  unit-distance graphs with bounded coloring search. Its benchmark registration remains planned.
- Standalone `algebraic_combinatorics` verifiers check small Bruhat intervals,
  Latin-square parity and supplied Rota basis rearrangements. These are not
  registered search tasks.
- The `cyclic_difference_set` standalone scorer checks candidate lists for five
  parameter sets. It reports exact matches and the negative L1 deviation of
  ordered difference counts. The runnable benchmark is pending.
- `libreevolve/runners/rust.py`: offline Rust candidate runner (`rustc`, or `cargo test`/`cargo bench` with `--offline`, an isolated per-run `CARGO_TARGET_DIR`/`CARGO_HOME` and a minimal environment), redacted JSON compiler/Clippy diagnostic feedback, integer-nanosecond timing scores and a typed skip when the toolchain is absent; a local subprocess, not a sandbox, and not yet wired into `Config`.
- Offline Kuhn poker oracle (`libreevolve.problems.benchmarks.imperfect_info_games.kuhn_poker.score`): scores supplied strategies and reports payoffs, best-response values, NashConv and exploitability. Training and task registration are planned.
- Example scope tiers (#828): `problems/benchmarks/example_scope.py` classifies every bundled `problems/examples/*` task as `smoke`, `toy` or `benchmark` in `example_benchmark_scope.v1` records, all `alphaevolve_comparable=False`, and fails closed on unclassified directories or comparable `smoke`/`toy` claims.
- Load-time problem preflight: `load_problem` rejects links in `initial_programs/`, `context/` and `held_out/`, held-out or credential leaks in task/context text, and non-canonical seed paths with a typed `ProblemLoadError`.
- Matrix artifact inventory: explicitly selected local regular files can be hashed and rechecked with bounded reads and portable relative names on systems with descriptor-relative no-follow access.
- Host-independent benchmark artifact path policy (#827): `safe_relative_path` rejects POSIX/Windows absolute, UNC, drive, traversal and NUL paths plus Windows device names, NTFS streams, trailing dots/spaces, control characters and lone surrogates, and `certify_result` shape-checks every declared artifact before any filesystem access.
- Line-ending invariant EVOLVE-BLOCK parsing and mutation for LF, CRLF (`autocrlf`) and CR files.
- Offline harness attribution: `tools/harness_attribution.py` validates a
  complete matrix of declared in-situ scores and matched baseline identities,
  then reports updating means, benefit maxima, independent loading and
  adherence rates, and possible ceiling compression. It runs no evaluations
  and does not establish held-out performance or validate provenance.
- Offline target-attainment comparison: `tools/sample_efficiency_compare.py` audits paired run metadata, then summarizes fully accounted logical LLM calls against explicit targets. Misses are censored at the shared budget; unsupported median ratios are undefined. This describes supplied records, not verified live evidence.
- Saved-run inspection, local HTML reporting and fresh candidate export checks.
  Opt-in `alpha export --reference-verify --reference-bundle PATH
  --reference-entrypoint NAME [--expected-reference-sha256 HEX]` also writes
  `export_manifest.json` and a fail-closed `export_verification_receipt.v1` from
  the hash-pinned reference verifier (completed runs only; not a sandbox).
- Offline `libreevolve show RUN` drill-downs (#416), combinable with `--json`:
  `--metric-archive NAME` lists saved MAP-Elites cells by island with normalized
  values checked against admitted, valid history rows. Cell placement is unverified,
  including after migration; the snapshot is not replayed. `--failures` counts
  fixed admission-reason categories and error presence without printing saved error
  text, distinguishing a missing stream
  from zero failures. If the archive retained no valid program, `--failures`
  still reports counts without showing rejected source (`best` is `null` in JSON).
  After a strict seed stop, `--failures` can show a retained valid seed for
  inspection only. Rejected seeds are never selected, even with `--full-source`.
  `--lineage ID` follows primary parents from root to the requested program
  and reports missing parents or cycles. These views inspect
  recorded evidence; they do not replay the archive or re-evaluate candidates.
- Portable verified run evidence bundles: `alpha bundle export RUN DEST` writes a relative-path, LF-normalized, redacted bundle with a content-addressed sha256 file list, and `alpha bundle check` fails closed on tampered, added or missing files and re-scores training and held-out in fresh workers (#335).
- Best-artifact export and verified export are bound to the run's validator
  boundary. Invalid, non-admitted or unpinned-validator best programs and
  drifted boundary records are refused with typed reasons, and
  `verify-export` rechecks the binding (#658).
- A local sanitized share-export workflow that inspects an allowlisted frozen
  record and renders deterministic static files without executing candidate code
  during rendering.
- The static website source and a local preview build. This does not
  include an approved authentic example or a deployment.

The parts of each epic that exist today are listed with the epic below.

## Open-source AlphaEvolve architecture

Each epic lists what is **available today** and what is **planned**. Planned
items are target subsystems, not current capabilities, until they land with
offline tests and the "Available today" lists are updated.

### 1. Core Loop & Async Distributed

- Available today: `core/rubric_evolution.py` provides a standalone offline
  criterion pool for explicitly labeled training batches. It compares each
  criterion with trusted primary rankings and leave-one-out peer votes, and
  reports insufficient evidence separately from pruning. Callers must establish
  data provenance; the pool is not connected to the runtime or a model.

- Available today (engineering preview): `core/curriculum.py` runs sequential
  `best_program` searches with `run_curriculum(problem, phases, base_run_dir,
  base_config=...)`. Each `CurriculumPhaseSpec` overrides the same base `Config`
  (default `Config()`), with independent limits and a fresh run directory.
  Each phase gets a fresh `run_id` unless the phase supplies its own. Duplicate
  IDs are rejected before execution. `curriculum_manifest.json` pairs each
  verified `run_id` with `best_program_id` so an unchanged winner can be traced
  to separate evaluations.
  The runner checks the winner's validator binding and workspace bytes, then
  re-evaluates that workspace as the next phase's sole seed under strict seed
  validation. It does not carry over scores, prompts or archive state.
  `curriculum_manifest.json` links verified phases and records training fitness
  deltas and summed local budget counters, not a shared cap or billing estimate.
  A partial manifest covers only the verified prefix. Offline tests use a fake
  LLM and a local validator. `top_k_archive` and `best_construction` are planned;
  `prepare_curriculum` accepts those modes but the runner rejects them up front.
- Available today: `core/exploration_schedule.py` provides standalone,
  deterministic constant, linear decay, cosine annealing and plateau boost
  exploration policies with offline tests. The loop and run artifacts do not
  yet use this policy.
- Available today: `core/loop.py` runs a serial, bounded loop that samples a
  parent, builds a prompt, requests one proposal, evaluates it and offers it to
  the program database. Local call, evaluation and runtime limits, cancellation
  and run-local seeded randomness are enforced.
  `core/remote_artifact_stream.py` provides a bounded workspace chunk manifest,
  a strict reader and an offline, in-memory `ArtifactStreamStore`. It negotiates
  missing chunks, sends each once, and verifies chunk, file and tree digests
  before returning the rebuilt files or updating its byte- and count-bounded
  LRU cache. `bytes_saved` counts cached and repeated payload bytes, excluding
  metadata. Network transport and worker integration remain planned.
  `core/async_coordinator.py` is a standalone building block: it runs
  evaluations on a bounded pool of local worker threads behind a bounded queue,
  rejects unknown, duplicate, stale or mismatched result receipts, and releases
  results to `ProgramDatabase.admit()` one at a time in submission order. It
  runs in a single process and is not a sandbox; a timeout stops waiting for an
  evaluation but cannot kill its thread. With `async_candidate_evaluation`
  enabled, `evolve()` uses it in one of two ways. `core/evaluation_window.py`
  overlaps the evaluator calls of one generation with the preparation of later
  proposals. `core/lookahead.py` (`async_generation_window` above one)
  overlaps later generations' sampling with evaluation on one worker. In both,
  recording, archive admission, failure logs and rewards stay on the main
  thread in submission order. Both are tested offline with fake LLMs and the
  local validator. `core/async_evaluator.py` puts an asyncio interface over
  that coordinator (awaiting backpressure, in-order release checks, interval
  overlap telemetry). The window and lookahead dispatch their evaluations
  through it by default (`core/async_evaluation_dispatch.py`, a blocking facade
  on a private event-loop thread). Offline tests show their results match the
  direct coordinator path. Their manifest records add the validated
  controller report and an exactly-once dispatch ledger, which counts work
  cancelled after it started as uncertain. The ledger can be saved and
  restored between segments, but `core/loop.py` does not yet save it, charge
  uncertain work to `RunBudget`, or set an evaluation timeout.
  `core/remote_worker.py` provides offline bounded, versioned request and result
  validation using coordinator tickets and workspace and result digests, plus
  an authenticated HTTP transport tested on loopback with an ephemeral port.
  The server accepts `127.0.0.1` or `localhost` and binds IPv4 loopback.
  The named environment variable must contain one ASCII bearer token with
  no whitespace, including trailing newlines. The transport limits messages
  to 16 MiB and checks receipt identity and declared response length.
  Shutdown stops admission of pending requests. Evaluations already admitted
  may finish after the context exits.
  One client deadline covers connection through response body. A separate
  server deadline covers request headers and body. Neither cancels evaluation.
  These digests do not authenticate senders; production listeners, remote
  execution policy and lease recovery are not provided. Jobs with a non-null
  `diff_error` stay local because the request carries only the workspace and
  ticket. The codec rejects those tickets and the coordinator rejects external
  receipts for them.
  Requests reject `source_copy_path` and
  require any static file `source_path` to be a canonical relative candidate
  path with forward slashes and no leading tilde. This applies to embedded
  and metadata-only files. Remove local labels and embed any required bytes
  before issuing a ticket.
  `core/async_sampler.py` runs proposal requests on bounded asyncio workers
  that each own one LLM, merging results in submission order. It is not wired
  into `core/loop.py` yet, so LLM calls stay serial even when
  `async_llm_sampling` is set. It is single-process and tested only with fake
  samplers. Dispatch tickets and execution records carry `base_archive_epoch`
  and `base_best_fitness` from the caller's `SamplerRequest.base_snapshot`.
  Both are null when no snapshot is supplied. `core/staleness_policy.py`
  compares snapshots offline and reports lag and action counts. A request
  for fresh work is a recommendation, not a completed rebase. Neither the
  sampler nor the loop applies these decisions or records actual repairs.
  `core/evolve_resume.py` lets `evolve()`
  write `core/controller_checkpoint.py` checkpoints at generation boundaries
  and continue a run from one in a new run directory, restoring the archive,
  evaluation cache, RNG, budget and LLM scheduler. Prompt-bandit, plugin and
  reward state start fresh, and lookahead and meta-prompt runs are refused.
  `distributed/throughput_benchmark.py` compares serial, local async and
  leased worker schedules using a deterministic offline simulation with matched
  work allowances; its results do not measure real machine throughput.
- Available today: `run` and `resume` handle SIGTERM and SIGINT cooperatively.
  The controller waits for in-flight calls, drains submitted evaluations in
  order and saves the aborted manifest and available best workspace. With
  checkpointing enabled it saves the latest complete generation boundary;
  partial generations retain the previous checkpoint and dispatch intents.
- Available today: [`FairScheduler`](../libreevolve/distributed/fair_scheduler.py)
  is a standalone local queue that limits pending and active jobs separately.
  Priority aging bounds how long accepted jobs wait for dispatch when service
  times are bounded and at least one worker keeps polling promptly.
- Available today (standalone, not wired into the loop): `core/evaluation_patience.py`
  tracks strict training-score improvements across completed evaluations, with
  validated state for resume and a signal for the external stopping reason.
- Available today: the standalone worker in `core/cascade_worker.py` runs local
  cascade jobs in spawned processes through `ProcessWorkerPool`. Offline spawn
  tests compare results with direct evaluation for multi-file workspaces
  containing binary files, check diff diagnostics and verify that malformed
  jobs fail before validator execution or candidate admission.
- Planned: an asynchronous pipeline in which proposal and evaluation overlap,
  and a controller with distributed evaluation workers, with archive and
  accounting mutations kept ordered. The controller will route cascade jobs
  to the pool, release results in submission order and charge evaluations to
  `RunBudget`.

### 2. LLM Ensemble

- Available today: the SDK-independent compatible-server policy validates
  explicit endpoints and the `generic`, `vllm`, `sglang`, and `llamacpp`
  flavors. HTTP and placeholder credentials require a syntactic loopback
  endpoint; the placeholder requires explicit opt-in and ignores ambient keys.
  If the credential variable is also `OPENAI_BASE_URL`, `OPENAI_ORG_ID`, or
  `OPENAI_PROJECT_ID`, the corresponding public setting must be explicit.
  This policy is standalone and is not yet connected to a backend or config.
- Available today: direct Anthropic backend callers can opt into ephemeral
  caching for an exact supplied prompt prefix. This is tested with a fake SDK;
  prompt boundary discovery and configuration integration remain planned.
- Available today: Gemini and Ollama share SDK-free HTTP retry classification,
  secret redaction and capped exponential backoff in `llm/provider_helpers.py`.
  Gemini also uses its ordered environment-key lookup. Both adapters keep
  their exact retry delays; helper callers can opt into full jitter by passing
  a run-local random generator. Verification is offline only.
- Available today: standalone UCB1-Tuned and epsilon-greedy selection helpers
  in `llm/bandit_policies.py` are tested offline; they are not registered as
  ensemble strategies.
- Available today (direct Python use): `LLMEnsemble` accepts exact-role
  exploration coefficients for bandit selection in `role_scoped` mode.
  Unlisted roles and `shared` mode use the ensemble-wide coefficient. This
  does not change reward accounting or override weighted role routes. The
  overrides are not exposed through run configuration.
- Available today: `llm/ensemble.py` schedules calls across configured backends
  with per-role limits and an `llm_calls.jsonl` ledger. Alongside UCB1 and
  throughput/depth strategies, `LLMEnsemble` supports `lane_schedule` for
  fast/strong routing. Offline tests exercise `build_llm(config)` with backend
  roles `fast` and `strong` and verify the default 80/20 split. Custom quotas
  are available on `LLMEnsemble` directly, not through `Config`.
  `llm/backend_registry.py` builds Codex OAuth
  (`llm/codex_cli.py`) and the optional Anthropic, Gemini, OpenAI and Ollama
  adapters, importing each provider SDK only when its backend is built.
  Per-provider sampling parameters and client context are validated when specs
  are parsed and forwarded to the adapters. Custom `module:Class` backends are
  checked without importing them, and are built only when the caller lists the
  exact import path in an allowlist (an opt-in, not a sandbox). Mixed-provider
  ensembles are tested offline with fake SDKs only. No live provider run is
  claimed. `Config.backends` accepts one or more entries of any registered
  type; Codex entries keep the `gpt-5.6-luna`/high lane, Ollama entries need
  an explicit loopback `host`, and `custom` entries still need the caller's
  allowlist, which config cannot supply. The shorthand parser accepts
  `gemini:gemini-2.5-flash` with an optional `api_key_env` variable name,
  but Config currently rejects that field for Gemini, so the optional CLI
  `--api-key-env` cannot yet be used with it. Literal credentials are rejected.
- Available today (standalone, tested with offline fakes): `llm/seed_semantics.py`
  maps sampling seeds by API mode. OpenAI Chat Completions, Gemini and Ollama
  forward best-effort seeds. OpenAI Responses, Anthropic Messages and Codex
  do not; Anthropic's constructor seed controls retry jitter only.
  `probe_repeated_call_reproducibility` calls the supplied backend directly,
  outside ensemble budgets. Use mocks or explicitly authorized runs only.
  Its optional `seed` checks the configured request seed before calling, or
  warns on unsupported routes. It compares later replies exactly to the first
  and checks OpenAI fingerprint or Gemini model-version drift when available.
  Matching replies do not guarantee replay.
- Available today (offline only, not wired into the ensemble):
  `llm/model_mix.py` compares fixed fast/strong call allocations over shared
  fixture seeds and declared compute limits, reporting coverage of usage data.
- Available today: `llm/response_schema.py` validates a bounded
  schema subset and strictly parses JSON responses with content-free errors.
  Ollama’s `generate` and `generate_cancellable` accept `response_json_schema`
  per call. They send the schema in the chat request’s `format` field and
  validate the reply before returning its text. The adapter preserves usage
  counts and does not retry schema failures. Tests use offline chat clients only.
  Other providers, ensemble configuration and feedback parsing do not yet
  use this contract.
- Planned: a config-level custom-backend opt-in and integration of the
  fixed-call allocator from `llm/model_mix.py` into the ensemble.
  Provider SDKs stay out of the core dependencies.

- Available today (standalone, not wired into the loop): `core/critique_pool.py`
  concurrently aggregates controller-authorized reviewer callbacks with active-mode
  validation and bounded reviewer count. Offline tests cover selection and cancellation;
  budget enforcement remains the caller’s responsibility, and improvement attribution
  requires later evaluation and loop integration.

### 3. Mutation Engines

- Available today: SEARCH/REPLACE diff and full-rewrite mutation modes over
  `EVOLVE-BLOCK` regions, with strict parsing (`core/diff.py`,
  `core/string_edit_parser.py`, `core/candidate.py`).
- Available today (#667): opt in with `mutation_mode: ast_evolve_block_diff`.
  Wrap SEARCH/REPLACE hunks in one `<<<BLOCK name` / `>>>BLOCK` section
  per existing `.py` file (`block_0` for the first unnamed region). Each
  SEARCH must match exactly once in the target, counting overlapping matches.
  Before and after the edit, the target must contain only complete Python
  statements in one suite, comments and whitespace. The surrounding AST and
  fixed text must stay unchanged. AST rejections record source, line and node
  type when available in `mutation_mode_selection`. No topology edits or
  fallback to unrestricted diff; this is a structural check, not runtime validation.
- Available today (operator only, not yet wired into the loop): a
  CodeEvolve-style semantic crossover operator (`core/mutation_operators.py`,
  `crossover_probability`, default 0.0) that picks a seeded, distant second
  parent from another MAP-Elites cell or island and falls back to point
  mutation with a typed reason.
- Available today: `problems/benchmarks/mutation_modes.py` compares recorded
  diff, full and adaptive runs offline by problem and seed under matching
  identities and compute limits. It reports attempted edits, failures and
  paired training fitness changes; it does not run models or rank held-out results.
- Available today (standalone, not wired into the loop): `core/strategic_planner.py`
  builds guarded planner requests and checks, bounds and hashes advisory guidance.
  Model role routing, budget accounting and persistence remain planned.
- Available today (standalone, offline fixtures): `core/basin_hopping.py`
  runs bounded `generate_config`, `improve`, and `perturb` callbacks. A plateau
  of rejected local moves triggers a jump. Refinement accepts only higher
  local scores, while the search retains the best score across jumps. It is
  not wired into the evolution loop or provider routing and does not reproduce
  the ImprovEvolve experiments.
- Planned: further edit strategies and policies for choosing between them.

### 4. Prompt Evolution

- Available today: `PromptSampler` builds prompts from the task, parents and
  inspirations; `core/meta_prompt.py` keeps a local prompt database that
  selects prompt variants and records their rewards.
  `tools/ablation_comparison.py` runs an offline, matched-budget comparison of
  context-only, meta-prompt-evolution and loss-only arms with positive and
  negative controls, using deterministic mock or replay fixtures only (see the
  [harness notes](research/2506.13131/ablation-comparison/README.md)). No live
  ablation has been run and no paper result is reproduced.
  `core/memory_system.py` is a standalone MemEvolve-style encode/store/retrieve/manage
  memory pipeline (rule-based encoding, TF-IDF/keyword/recency retrieval, versioned
  snapshots); it is not yet wired into the prompt or loop (#366).
  `core/context_pruner.py` provides standalone optional-context selection with
  redundancy and stale-detail checks; it is not wired into prompt rendering.
- Available today (#459): workers sharing one `PromptDatabase` read detached
  snapshots via `select()` and `all()` without taking the writer lock.
  `record_result(id, reward)` serializes the use count and normalized reward
  update, appends a score to `prompt_history.jsonl`, then publishes the snapshot.
  [Offline tests](../tests/core/test_async_prompt_database.py) check eight workers
  applying 320 fixed ID/reward pairs in forward and reverse waves. Both schedules
  give the same per-ID counts and sums for these exact binary fractions, and
  each history replays to its own final state. Adaptive choices can depend on
  timing, and floating-point rounding can depend on update order. Separate
  instances writing the same file are not coordinated.
- Available today (offline fixtures only): `tools/harness_ladder.py` compares
  H0–H3 scripted callbacks with matched task, repository, seed and call
  budget, isolated progressive context, five outcomes and intervention
  counts. Each arm gets fresh copies of the JSON data visible at its level.
  Guidance starts at H1, memory at H2 and verification at H3. The harness
  rejects non-serializable inputs such as bound methods before callbacks run.
  Post-run assessment is separate from agent-visible context.
  Fixture-reported checks and usage are not independent verification or
  evidence about live models.
- Available today (prompt only, not yet wired into the loop): context-policy
  `mutation_instruction_variant` values `exploratory` (breadth) and
  `depth_refinement` (depth on near-optimal elites), plus a `crossover` variant
  for #839's partner section, and a pure explore/exploit selector,
  `select_mutation_instruction_variant` (#368).
- Available today (offline only): `core/exemplar_selector.py` selects successful
  training lineage edits and supplies copy-guard examples. Prompt assembly and
  loop integration remain pending (#463).
- Available today (standalone): `core/feedback.py` builds critique prompts and
  grades evaluated candidates under `feedback:<grader>` roles. Offline tests
  verify that a grade blocked by an ensemble call limit does not inherit a
  previous grade or critique call. Config-driven grading and pre-mutation
  critique/revision in the run loop remain planned (#647).
- Planned: model-written meta-prompt and instruction evolution, logged with the
  same provenance as program candidates.

### 5. Population/QD

- Available today: `core/seed_expander.py` provides a standalone bounded seed
  expansion helper with injected proposals, candidate edit validation,
  workspace deduplication, `simple_baseline` origins and
  `automated_baseline_generator` contribution roles. It does not call models, evaluate
  seeds or assign islands; loop integration remains planned.
- Available today (standalone, not wired into prompt selection): offline failed
  proposal retrieval using bounded Python AST bigrams and normalized exception
  signatures, with held-out filtering (`population/semantic_failure_retrieval.py`).
  Source must be supplied by the caller.
- Available today: `ProgramDatabase` combines an island model with migration
  and MAP-Elites cell retention (`population/islands.py`,
  `population/map_elites.py`). Admission and sampling eligibility are distinct.
- Available today: the TF-IDF `diversity` descriptor is snapped onto a fixed
  1e-9 grid (exact half-to-even rounding; NaN maps to 0.5, infinities clamp)
  before binning, admission events and archive snapshots. Cells and snapshot
  digests therefore stay the same despite last-bit BLAS differences between
  x86_64 and arm64. Offline tests simulate that drift; no hardware
  cross-check is claimed beyond CI.
- Available today: `population/illumination.py` reads three-axis MAP-Elites
  snapshots to produce coverage, normalized QD-score, maximum selection score,
  score-weighted entropy and deterministic JSON or a labelled SVG slice. This
  standalone API does not change the archive and is not wired into CLI or HTML.
  Reports accept up to 213 decimal digits in `bins` so that `total_cells` fits
  Python's strictest JSON integer conversion limit. SVG slices allow up to
  10,000 rectangles.
- Available today: a standalone snapshot diversity monitor reports cell occupancy
  entropy, token diversity and cell churn, with a finite collapse rescue signal
  (`population/diversity_monitor.py`). Island sampling and persistent events
  are not connected to this monitor.
- Available today: `map_elites_descriptor_mode: ast_structural` assigns cells
  from the primary Python source alone. `population/descriptors.py` projects
  six fixed features onto control flow, recursion/comprehensions and vocabulary.
  Archive growth cannot move these coordinates. Unparseable source is rejected
  as `missing_fixed_descriptor`. Default axes and TF-IDF behavior are unchanged.
- Available today (standalone, not yet wired into parent selection):
  `population/lexicase.py` provides epsilon-lexicase selection over normalized
  objectives or explicit training cases, with caller-owned randomness and
  held-out name screening.
- Available today: `population/novelty_archive.py` scores fixed named training
  descriptors by behavioral k-nearest-neighbor distance and retains a bounded
  deterministic archive. AST novelty sampling reuses the scorer on the eligible
  pool without carrying archive state between draws. Standalone callers must
  ensure descriptors come from training evidence.
- Available today: standalone `population/mcgs.py` provides a code-state DAG,
  reference provenance and budget-scheduled UCB selection with path updates.
  It is not connected to mutation execution, plugins or archive sampling.
- Planned: configurable behavior descriptors and multi-objective archives.

### 6. Evaluation & Sandboxing

- Available today: set top-level `profiling: true` in `metrics.yaml` to record
  `wall_sec`, `cpu_user_sec`, `cpu_system_sec` and `peak_rss_kb` (KiB) in
  `metadata.profiling_metrics` for each evaluator attempt that ran a subprocess.
  Retry records retain their own profiles; refused attempts have none. These
  diagnostics are off by default, require no budget and do not affect fitness.
  Wall time covers the whole attempt. Check `measurement` and `attribution`:
  cold POSIX child counters are process-wide, can include concurrent children
  and only reveal RSS when the high-water mark increases. Warm `wait4` readings
  describe a single child. Each CPU or RSS field is null if any subprocess
  lacks that reading, and Windows job
  commit is not reported as RSS. Restricted-host and OCI candidate commands
  have unavailable CPU and RSS measurements: the attempt profile reports
  those fields as null even if the scorer was measured, and marks the missing
  candidate measurements in `measurement` and `attribution`.

- Available today: `core/proof_obligations.py` checks standalone declarative
  linear integer obligations over bounded domains using exact interval bounds
  and bounded deterministic enumeration. To keep counterexamples JSON-compatible,
  domain endpoints are limited to 4,300 decimal digits or Python's active
  conversion limit if lower. It reports counterexamples and
  inconclusive results; it is not wired into the evaluator or loop. Optional
  solver support remains planned.

- Available today: a staged local evaluator cascade (`core/evaluator.py`) and
  fresh-subprocess candidate verification on named training and held-out cases
  (`alpha_verify_worker.py`). `core/evaluator_subprocess.py` holds the validator,
  embedded evaluation and preflight scripts, the environment builder, and
  Windows job and POSIX process-group cleanup. `core/evaluator.py` re-exports
  these names and still controls when to launch each subprocess.
  Validator allowlists reject the following variables case-insensitively.
  The environment builder also filters them for direct callers.
  - Python: `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONBREAKPOINT`,
    `PYTHONINSPECT`, `PYTHONWARNINGS`, `PYTHON_PRESITE`, `PYTHONPLATLIBDIR`,
    `PYTHONPYCACHEPREFIX`, `PYTHONEXECUTABLE`, `__PYVENV_LAUNCHER__`.
  - Linux: `LD_PRELOAD`, `LD_AUDIT`, `LD_LIBRARY_PATH`.
  - macOS: `DYLD_INSERT_LIBRARIES`, `DYLD_LIBRARY_PATH`, `DYLD_FRAMEWORK_PATH`,
    `DYLD_FALLBACK_LIBRARY_PATH`, `DYLD_FALLBACK_FRAMEWORK_PATH`,
    `DYLD_VERSIONED_LIBRARY_PATH`, `DYLD_VERSIONED_FRAMEWORK_PATH`,
    `DYLD_IMAGE_SUFFIX`, `DYLD_ROOT_PATH`.

  The builder sets `PYTHONNOUSERSITE=1` and `PYTHONDONTWRITEBYTECODE=1`.
  The alpha and reference verification workers use `-I -B` to disable the user
  site and bytecode writes even when Python ignores environment settings.
  Local subprocess execution is not a security sandbox. Candidates and validators
  retain access to host files and the network with the user's permissions.
- Available today: `tools/evaluator_equivalence.py` compares trusted synthetic
  probe scores from explicit proxy and reference callbacks. Pass `seed=config.seed`
  for repeat, line-ending, comment, docstring and case-order checks. Complete
  baseline pairs supply tie-aware Spearman rho, Kendall tau-b and rank inversions.
  It is an offline diagnostic, not independent verification or a sandbox;
  callers must establish that case order is semantically irrelevant. Integer
  scores and seeds are limited to 640 decimal digits for JSON serialization;
  larger scores fail evaluation and larger seeds are rejected. Comment variants
  preserve all line endings and are skipped if the syntax tree changes.
  The docstring check changes the spelling of one existing docstring without
  changing its value or the syntax tree, and skips probes without a docstring.
- Available today (offline utility, not wired into the evaluator):
  `core/workload_runner.py` prepares a stage-bounded inner workload allowance
  and a fresh run-local incumbent path. Before expiry, callers can capture a
  complete length-and-SHA-256 witnessed snapshot and independently recompute
  its score over the retained bytes. Recovery preserves the last verified
  snapshot. Without one, a missing file is `absent` and an inaccessible or
  replaced destination is `partial`. An uncaptured file is `partial` before
  expiry and `stale` afterward. A failed capture can give a more specific
  reason such as `score_mismatch` only if the file metadata still matches
  and a bounded, identity-checked reread confirms the digest of the bytes
  read during capture. After close, recovery uses only the
  verified snapshot or the last capture result (defaulting to `absent`).
  The caller must supply an independent verifier, serialize capture with its
  completion records, close the budget (or use it as a context manager) to
  release its pinned directory handle, and clean up the destination. Process launch, budget
  charging, and archive admission remain with their existing owners.
- Available today: an internal, unregistered Wasmtime 24 CLI launcher
  (`core/sandbox_wasm.py`) accepts digest-pinned module bytes, requests fuel
  and per-linear-memory limits, and grants no directories or networking.
  Offline tests use a fake runtime; enforcement depends on Wasmtime. The
  candidate runner integration and packaged example remain planned.
- Available today: optional `depends_on` stage graphs
  (`core/stage_scheduler.py`). Stages run one at a time in dependency order,
  and a failing stage prunes every stage that has not started yet. See
  [evaluation cascade](evaluation-cascade.md#stage-dependency-graphs).
- Available today: a standalone bounded stage pipeline (`core/stage_pipeline.py`)
  overlaps explicit fast filters and heavy callables across candidates, prunes
  failed filters, and releases results in submission order. It is not wired
  into the search loop or evaluator allowances.
- Available today: on POSIX, a validator or policy-governed external command
  that runs under a CPU or memory limit also gets `RLIMIT_CORE = (0, 0)`. On
  Linux, CPU-limited evaluator runners also clear the dumpable flag. So a
  `SIGXCPU` kill or a crash does not write a core file or start a core-dump
  helper. This does nothing on Windows, which has no core files.
- Available today: the low-level OCI runner's `OciSandboxConfig` requests equal
  soft and hard core dump limits (zero by default), an optional positive open
  file limit, and an optional local seccomp JSON profile pinned by an explicit
  SHA-256 digest. The runner validates bounded regular-file bytes before giving
  a private copy to the runtime and cleans up that copy after launch. Launch
  policy checks the exact configured security options before invoking the
  runtime; enforcement remains the container runtime and kernel's
  responsibility. Problem configuration and artifact transfer are still
  planned.
- Limit: the run-wide `max_evaluator_*` work limits are soft. They stop new
  evaluations, but they do not reserve work before each subprocess.
- Planned: a hard per-subprocess reservation for those limits, which needs
  the search loop to pass its remaining allowance into the evaluator. Pipeline
  dispatch and allowance integration are also planned.
- Planned: optional container or VM isolation. It will be described as an
  option with its own limits, never assumed to make untrusted code safe.

### 7. Math & Systems Benchmarks

- Available today: the standalone `verify_nikodym` checks supplied point sets
  over small prime fields within enumeration limits. It checks that every
  ambient point has a punctured line in the set and reports the first failure
  in lexicographic order. It does not support extension fields or certify
  optimality.
- Available today: `problems/benchmarks/cuda_ptx_occupancy.py` simulates launch
  resource limits, warp occupancy, lane-address bank conflicts and global
  segments, and checks claimed tile index coverage against a CPU reference.
  It checks per-axis block dimensions and per-block shared memory limits.
  Partial warps reserve full warp resources. Address counts average across
  warps using only active lanes. The score is a simulation heuristic.

- Available today: `problems/benchmarks/algebraic_combinatorics/bruhat.py`
  decodes simple reflections, compares rank matrices in strong Bruhat order
  and checks supplied Boolean interval isomorphisms under a work limit.
- Available today: `problems/benchmarks/algebraic_combinatorics/berczy.py`
  validates Latin squares and counts even and odd squares in supplied batches.
  `verify_rota_basis_exchange` checks a supplied row permutation per basis
  using exact integer arithmetic. The input rows and rearranged columns must
  be bases over the rationals with integer coordinates. It does not search
  for a witness or establish a general existence result.

- Available today: `problems/benchmarks/marl_coordination.py` simulates
  two-player repeated matrix games with local seeded randomness and reports
  mean team reward and cumulative external regret. It is not registered as a
  benchmark and does not include held-out evaluation.
- Available today: `problems/benchmarks/marl_grid_coordination.py` runs bounded,
  seeded grid episodes for two agents with local observations, separate policy
  state and simultaneous movement. It reports a deterministic trace and mean
  team reward for a shared goal. Benchmark registration and held-out evaluation
  remain planned.
- Available today: `problems/benchmarks/matrix_results.py` reads bounded matrix sweep spaces, scalar fields and near-integrality diagnostics as canonical offline records. Approximate diagnostics do not certify a scheme; exact certification remains a separate check.
- Available today: `tools.witness_export.export_witness` rechecks supplied
  tensor witness records and claims and exports a standalone exact verifier
  bundle. Saved-run witness discovery and CLI integration remain planned.

- Available today: the bundled [geospatial_downscaling example](../libreevolve/problems/examples/geospatial_downscaling/README.md)
  uses `problems/benchmarks/geospatial.py` to downscale synthetic precipitation
  from 8×8 to 32×32 with elevation inputs. It checks each 4×4 block mean and
  scores spatial RMSE and 95th-percentile skill. Separate terrain regimes are
  for explicit post-search reporting only, not evidence of real weather skill.

- Available today: the [finite sums and differences example (C6)](../libreevolve/problems/benchmarks/sums_differences/README.md)
  checks lists or tuples of 2–512 distinct nonnegative built-in integers including
  zero. `verify` computes `|U+U|`, `|U-U|` and `max(U)` exactly. The objective is
  to maximize the floating-point approximation of `theta`. `evaluate` runs
  candidate source and encodes maxima longer than 640 decimal digits losslessly
  in Base64 for JSON. This example does not cover the asymptotic sequence problem.
- Available today: bundled Python benchmarks include graceful labeling with
  exact integer verification, partial scoring, and a separate held-out evaluator.
  A bounded standalone Hadamard verifier checks integer signs, exact
  orthogonality, off-diagonal penalty, and the skew condition.
  An offline three-tier storage simulator scores caller-supplied synthetic traces;
  it is not a registered example or a measurement of real devices.
  Exact graph crossing utilities count adjacent-layer inversions and proper
  straight-line segment intersections for a given drawing; these distinct
  models do not establish graph crossing-number optima. They do not include a
  runnable graph crossing task.
  An exact rational 2D star-discrepancy utility supports up to 64 points;
  a runnable low-discrepancy example is not yet bundled.
  A standalone cache-policy simulator supports set-associative traces and a
  reference LRU policy. A runnable cache benchmark is still planned.
  The standalone MOLS verifier checks Latin squares and pairwise orthogonality
  exactly and reports pair coverage. The bundled `latin_squares_mols` task
  targets 3, 4, 6 and 2 squares at orders 4, 5, 7 and 10 respectively. It
  requires symbols `0..n-1` and scores mean pair coverage separately from
  exact success. The seed falls short of orthogonality at order 10.
  The standalone binary codebook verifier checks exact Hamming distances and
  optional constant weight; it is not a runnable benchmark example.
  A standalone integer van der Waerden coloring verifier checks supplied
  two-color length-four and length-five and three-color length-three instances;
  it does not provide a registered benchmark or search. Standalone verifiers
  `verify_sphere_packing`, `verify_disc_packing` and `verify_hypergraph` check
  supplied unit-cube sphere packings, supplied disc packings in strictly convex
  polygons, and bounded clique witnesses in uniform hypergraphs, respectively
  (`libreevolve/problems/benchmarks/math_67_packing_and_hypergraph.py`);
  they do not provide registered benchmarks or searches. A standalone regular
  graph verifier checks simple 3- and 4-regular graphs of up to 64 vertices,
  girth, exact independence fractions up to 24 vertices and witness lower
  bounds above that cutoff. Exact rational Hoffman certificates validate a
  proposed least-eigenvalue lower bound and report its margin over the verified
  fraction, distinguishing conservative spectral bounds from exact eigenvalues.
  This is not a registered benchmark.
  The standalone B.7 verifier `verify_hexagon_packing` checks supplied
  packings of eleven or twelve unit regular hexagons using exact
  quadratic-field rotations. It does not search for packings or prove
  optimality.
  For B.8, `verify_distance_ratio` checks the exact ratio of maximum to
  minimum squared pairwise distance. `appendix_b_validators.verify_witness`
  binds `DistanceRatioWitness` to 16 points in 2D or 14 in 3D. For B.9–B.10,
  `verify_heilbronn` normalizes the minimum triangle area by the containing
  triangle's area (11 points) or the points' convex hull area (13 or 14 points).
  These checks do not supply an NLP optimizer or reproduce the reported bounds.
  A standalone radial Fourier verifier checks strict positivity at the origin
  and half-line signs for bounded rational Laguerre coefficients in dimensions
  4, 8 and 24. Root isolation can be inconclusive when it reaches the
  subdivision budget or the bit limit for Sturm remainder arithmetic.
  The verifier supplies no density score or registered benchmark.
  Research dossiers under
  [docs](README.md#research) are documentation only.
- Available today: a standalone online bin-covering helper simulates causal
  placement and reports an exact volume-bound score. It is not a registered
  benchmark or a held-out evaluator.
- Available today: an internal SQLite scorer compares typed result multisets
  across three fixtures and measures query execution. Candidate packaging and
  CLI registration remain planned.
- Available today: the standalone [symbolic regression scorer](../libreevolve/problems/benchmarks/symbolic_regression.py)
  scores bounded arithmetic expressions by negative RMSE and inverse node count.
  Callers supply samples, choose training and holdout splits, and handle archive
  integration. The bundled `symbolic_regression` example supplies fixed splits,
  declares both maximization objectives and reserves `evaluate_holdout` for
  post-search reporting.
- Available today: the offline register-allocation scoring kernel validates explicit
  synthetic interference graphs and allocations, and reports weighted spill costs
  and move savings with a deterministic greedy baseline. CFG extraction, packaged
  tasks, and held-out generation are still planned.
- Available today: `libreevolve.tools.nlp_baseline.run_circle_packing` runs
  offline SciPy SLSQP starts under a cooperative elapsed-time budget. It only
  detects SCIP availability and runs separately from the ablation runner.
- Available today: standalone `libreevolve.tools.nlp_polisher.refine_circle_packing`
  refines a supplied feasible circle packing with SLSQP, retaining the best
  verified result under a cooperative time budget. A native solver call can
  overrun that budget.
- Available today: a standalone offline Ramsey verifier checks two-color
  constructions for forbidden cliques and includes an editable five-cycle seed.
  It is not integrated into the optimization workflow or a held-out evaluator.
- Available today: the offline Kuhn poker oracle scores supplied strategies and
  reports payoffs, best-response values, NashConv and exploitability.
- Available today: `problems/benchmarks/vehicle_routing.py` checks supplied
  multi-depot tours for capacity, time windows and one visit per customer.
  `vehicle_routing_regret.py` builds deterministic regret-insertion and
  nearest-neighbor tours and compares complete feasible results by distance
  and fleet count. Example packaging, candidate evaluation and holdout maps
  remain planned.
- Available today: the standalone DNA consensus scorer reports exact edit
  distance, bounded accuracy and a capped Phred-like score. Separate synthetic
  training and held-out fixtures provide aligned reads and quality scores.
- Available today: the [quantum syndrome decoder](../libreevolve/problems/examples/quantum_syndrome_decoder/README.md)
  example uses `quantum_decoder.py` to check the X component of Pauli errors
  in repetition and rotated planar surface codes. Python decoders receive
  ideal Z-check measurements under seeded noise. Search uses training logical
  accuracy only; `evaluate_holdout` separately reports accuracy on larger
  codes at higher noise.
- Available today: offline unsigned multiply and multiply-accumulate vector
  generation and result comparison (`libreevolve/problems/benchmarks/verilog_rtl_harness.py`),
  with exhaustive or sampled coverage and explicit output truncation.
- Available today: the standalone Schur partition checker verifies exact
  coverage and sum-free classes for three, four or five classes; seed
  generation and bundled CLI integration remain planned.
- Available today: opt-in offline bin-packing distribution comparisons in
  `problems/benchmarks/binpacking_distributions.py` generate separate seeded
  training and reporting cases for uniform, Weibull and exact-fill triplet
  distributions. Per-family reports compare verified packings to L1/L2 bounds
  and first-fit and best-fit baselines, one split at a time.
  They do not change onboarding scores or supply search feedback; see the
  [distribution comparison notes](binpacking-distributions.md).
- Available today: the standalone job-shop simulator provides deterministic
  integer-tick dispatch and FIFO/SPT comparisons on locally generated instances.
  A bundled job-shop task and held-out evaluation remain planned.
- Available today: the offline FHE NTT scheduling microbenchmark checks small
  cyclic and negacyclic modular transforms and products against independent
  references and scores a documented simulated cycle and spill model. Its CKKS
  arithmetic verifier checks supplied polynomial products independently in each
  residue limb using exact integer convolution and negacyclic reduction, and
  checks ring automorphisms as signed coefficient permutations, including
  exponents that wrap past the polynomial degree. It rejects malformed
  dimensions, inconsistent moduli, noncanonical residues and invalid
  permutation parameters before awarding efficiency credit. The deterministic
  cost breakdown uses the scheduling model's register pressure and matrix versus
  vector work assumptions. This does not cover TFHE, encryption, key material or
  hardware execution, and is not a measurement of TPU performance or a security
  assurance.
- Available today: a bounded online knapsack simulator and exact offline integer
  oracle can score caller-supplied streams; the example task and held-out
  evaluator are still planned.
- Available today: `problems/benchmarks/graph_layout.py` scores supplied
  vertex orderings exactly for bandwidth and profile and provides a
  deterministic Cuthill–McKee baseline. `score_layout` accepts a permutation of
  integer vertex IDs as a list, tuple, `range`, `collections.UserList`, or
  another non-text sequence. Strings, `bytes`, and `bytearray` are invalid
  orderings. Graph generation, held-out evaluation and runnable graph benchmark
  packaging remain planned.
- Available today: `problems/benchmarks/resilient_routing.py` provides a bounded
  synthetic routing evaluator with failure sampling and an equal-cost baseline.
  It does not include a training task or held-out topology corpus.
- Available today: `problems/benchmarks/cvar_portfolio.py` provides synthetic
  correlated training and stress returns using distinct seeds, allocation
  validation and empirical CVaR scoring offline. The executable problem
  and candidate seed are still planned.
- Available today: the internal `problems/benchmarks/grid_dispatch_adapter.py`
  runs `dispatch_generators` offline on copied scenario inputs and checks the
  length and finiteness of the returned generator vector. A caller-supplied
  verifier determines feasibility and generation cost. Feasible dispatches
  score by negative verified cost. The power-flow solver, runnable benchmark
  and held-out evaluation remain planned.
- Planned: Kuhn poker training and task registration.
- Planned: register the DNA consensus example and integrate it with search.
- Planned: mathematical-construction and systems tasks with documented
  evaluators and held-out cases kept outside editable workspaces and prompts.
  RTL simulator execution and synthesis remain future work.

### 8. Multi-Language Runners

- Available today: Python seed programs with Python validators.
- Planned: runners for other languages behind the same evaluator contract.

### 9. Optional Plugins/ThetaEvolve

- Available today: Python callers can pass `GZeroCoevolutionPlugin` to
  `evolve()` for [synthetic hint diagnostics](plugins.md#internal-synthetic-diagnostics).
  This internal Python-only hook uses caller-supplied callbacks to compare
  labels with and without hints. It rejects batches where all valid case
  labels are true or all are false, reports coverage and rejection counts,
  and leaves evaluator scores unchanged. The hook has no registry activation
  and performs no live generation or training.
- Available today: the standalone offline advisor
  `libreevolve.plugins.evox_meta.advise` reads saved training summaries and
  current settings. It uses rolling best-fitness gains and archive occupancy
  entropy to return bounded policy proposals with reasons and supporting
  evidence. It does not apply or persist changes or validate them against
  live models. The internal `_replay_advice` helper simulates these proposals
  across generations and returns a separate evidence snapshot for each changed
  field without writing to the run manifest or history.
- Available today: an explicit, standalone TTT-Discover-inspired state selector
  and entropic reward weighting helper (`libreevolve/plugins/ttt_discover.py`).
  These helpers do not register a plugin, alter default sampling, train a model,
  or use held-out evaluation.
- Available today: the offline `ParentSelector`
  (`libreevolve/plugins/ttt_discover_parents.py`) selects among caller-supplied
  eligible retained Programs and tracks public offspring rewards per parent.
  It has no runtime sampling or archive integration.
- Available today: a declaration-only
  [model-update contract](model-update-contract.md) validator
  (`libreevolve/model_update_contract.py`) checks proposed ThetaEvolve-style
  inputs, identities, resource bounds, failure handling and review records; it
  authorizes and performs no training or live evaluation. A standalone
  [fictional duplicate-admission replay](research/thetaevolve/README.md#mock-duplicate-admission-replay)
  validates and replays pre-scored batch slots; it is not a plugin adapter or
  evidence of ThetaEvolve parity.
- Available today: the standalone [CoralKB repository](../libreevolve/plugins/coral_kb.py)
  lets islands share caller-distilled training notes in bounded, process-local
  memory. Persistence and plugin integration remain outside its scope.
- Available today: the reward shaping gate
  (`libreevolve/plugins/adaptive_reward_shaping.py`) accepts an injected offline
  critic. `diagnose()` sends it a synthetic summary of up to 4,096 characters
  and validates the reported bottleneck and proposed inert reward term.
  The bottleneck and term description each allow up to 1,024 characters,
  and the term identifier allows up to 256. Diagnosis leaves the gate unchanged.
  `promote_diagnosis()` requires explicit paired evidence from control and
  proposed observations. The gate rolls back on a later loss of validity or
  strict primary ordering. It does not execute rules, train models or change
  archive fitness.
- Planned: separately installed ThetaEvolve-style extensions.

### 10. Observability & Provenance

- Available today: run artifacts (`manifest.json`, history, failure and
  quarantine streams, `archive_events.jsonl`, `llm_calls.jsonl`,
  `best_workspace/`), git and runtime provenance, the HTML report, verified
  export, sanitized share export and release-artifact provenance checks. See
  the [artifact contract](run-artifacts.md). The offline
  `tools/benchmark_bundle.py` library serializes explicit problem identities
  and validated run records after paired fairness checks, separating held-out
  scores and effects from run identities and recording artifact hashes.
  The `heldout_paired_comparisons` section of `summary.json` uses the same
  rows as `paired_stats.csv`, with `null` for an unavailable permutation
  p-value or non-finite derived statistic; CSV uses empty cells and Markdown
  shows "not computed" for unavailable values it displays. The Markdown report
  shows metric direction alongside paired effects.
  It does not ingest run directories or publish bundles. In its CSV files,
  text beginning (after whitespace) with `=`, `+`, `-`, `@`, or an apostrophe
  gets one leading apostrophe; remove that first apostrophe to recover the text.
- Available today: `tools/render_geometry_svg.py` renders explicit circle, point,
  hexagon and step data as standalone deterministic SVG with SHA-256 metadata.
  It is an offline building block, independent of reports and verification.
- Available today: `tools/granularity_sweep.py` replays scripted responses
  offline across matched seeds, varying proposals per generation, parse retry
  limits and critique on/off under the same call ceiling per cell. It breaks
  down the gaps between requested, parsed and accepted proposals, separating
  parse failures and rejections from unfinished or unreached slots. Hallucination
  and over-pruning rates use explicit fixture labels only; missing labels are
  counted separately. This is not a live model evaluation or a paper reproduction.
- Planned: lineage views, dashboards and cross-run comparison that read the
  same artifacts.

## Intentionally outside the public lane

- Generic arbitrary-repository optimization.
- A public multi-provider or plugin marketplace.
- Treating local subprocess execution as a hardened or security sandbox.
- Guaranteed improvement, optimality, universal correctness or benchmark wins.
- Live-model evidence or dollar caps inferred from offline tests; subscription
  and API charges may remain unknown.
- Native Windows live parity or an external-usability claim.
- Automatic upload and telemetry, public sharing without separate approval, or
  a package-registry release.

## Planned or proposed work

- The epic-level target subsystems listed above.
- A reviewed authentic example viewer with a reproducible, sanitized result.
- Website publication and organization-surface integration after their
  destinations, assets and settings receive separate review.
- A separately approved educational Three-Call Challenge with a held-back
  evaluation protocol, if it is pursued.

Planned items are not current capabilities, launch commitments or permission to
change settings. See the [release checklist](release-checklist.md) for the
evidence and authorization gates.
