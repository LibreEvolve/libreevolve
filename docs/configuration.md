# Configuration

Engineering preview. A run is configured by the `Config` dataclass in
`libreevolve/core/config.py`. This page lists every field with its default on
`main`; `tests/test_ported_guides_docs.py` checks the tables against the
dataclass.

## Layers

The effective config is built in this order, each layer replacing whole
top-level values from the one before (lists are never merged):

1. `Config` defaults (below).
2. The problem's `config.yaml`.
3. A `--config PROFILE` YAML file; see [config profiles](config-profiles.md).
4. `--backend TYPE[:MODEL]` (with optional `--api-key-env NAME`) or the
   repeatable `--backends TYPE[:MODEL]`; see [backends](backends.md).
5. Explicit CLI flags such as `--max-generations`.

An omitted flag leaves the configured value.

## `config.yaml` rules

The CLI reads `config.yaml` strictly:

- It must be a regular UTF-8 file, not a link. A missing file means "no
  overrides".
- Duplicate keys at any level are rejected, and the top level must be a
  mapping with string keys.
- Every top-level key must be a `Config` field. Unknown keys raise
  `ConfigError` ("Unknown config keys in config.yaml").
- `problem_name` is rejected; use `run --run-name` to name the output
  directory.
- Literal credentials (keys such as `api_key`, `token` or `password`, or
  secret-looking values) are rejected; reference environment variables with
  `api_key_env` instead.
- `Config.validate()` then checks nested blocks such as `backends`,
  `eval_stages` and `compute_budget`, and rejects unknown nested keys.

Example (values are illustrative):

```yaml
max_generations: 5
max_evaluations: 12
max_runtime_seconds: 600
max_llm_calls: 6
max_llm_provider_attempts: 6
eval_timeout_sec: 20
mutation_mode: diff
n_islands: 2
```

## Engineering-preview rules

`Config.validate()` enforces these rules for every run:

- `max_evaluations`, `max_runtime_seconds`, `max_llm_calls` and
  `max_llm_provider_attempts` must be set (not `null`).
- `max_llm_tokens`, `max_llm_cost_microusd`, `llm_role_token_limits` and
  `llm_role_cost_microusd_limits` must stay unset: subscription charges are
  unknown, so LibreEvolve offers no token or dollar cap and the CLI has no flag
  for them.
- A `codex` backend must use `gpt-5.6-luna` with `reasoning_effort: high`.
- `ollama` backends need a loopback `host`.

## CLI flags and fields

`run` and `resume` share these flags, each setting one field:

| Flag | Field |
|---|---|
| `--max-generations`, `-g` | `max_generations` |
| `--max-evaluations` | `max_evaluations` |
| `--max-evaluator-seconds` | `max_evaluator_seconds` |
| `--max-runtime-seconds` | `max_runtime_seconds` |
| `--proposals-per-generation` | `proposals_per_generation` |
| `--max-llm-calls` | `max_llm_calls` |
| `--max-llm-provider-attempts` | `max_llm_provider_attempts` |
| `--max-llm-seconds` | `max_llm_seconds` |
| `--llm-max-retries` | `llm_max_retries` |
| `--llm-max-call-attempts` | `llm_max_call_attempts` |
| `--llm-fallback`, `--no-llm-fallback` | `llm_fallback` |
| `--llm-max-response-chars` | `llm_max_response_chars` |
| `--llm-call-history-max` | `llm_call_history_max` |
| `--llm-call-timeout-sec` | `llm_call_timeout_sec` |
| `--prompt-max-chars` | `prompt_max_chars` |
| `--prompt-max-estimated-tokens` | `prompt_max_estimated_tokens` |
| `--explore-ratio`, `-e` | `explore_ratio` |
| `--parent-selection-strategy` | `parent_selection_strategy` |
| `--inspiration-strategy` | `inspiration_strategy` |
| `--mutation-mode` | `mutation_mode` |
| `--seed` | `seed` |
| `--run-name` (`run` only) | `problem_name` (output directory name) |
| `--overwrite` (`run` only) | `run_collision_policy: overwrite` |

`--plugins` selects [plugins](plugins.md), which have no `Config` field.

## Fields

Defaults are shown as Python values; write `null`, `true` and `false` in YAML.


### Run budgets and limits

| Field | Default |
|---|---|
| `max_generations` | `3` |
| `max_evaluations` | `4` |
| `max_evaluator_seconds` | `None` |
| `max_evaluator_subprocess_attempts` | `None` |
| `max_evaluator_stage_samples` | `None` |
| `max_evaluator_retry_attempts` | `None` |
| `max_evaluator_timeouts` | `None` |
| `max_evaluator_sample_budget_exhaustions` | `None` |
| `max_evaluator_stage_budget_exhaustions` | `None` |
| `max_runtime_seconds` | `900.0` |
| `proposals_per_generation` | `1` |

### Asynchronous pipeline

| Field | Default |
|---|---|
| `async_candidate_evaluation` | `False` |
| `async_evaluator_workers` | `2` |
| `async_evaluation_queue_capacity` | `4` |
| `async_llm_sampling` | `False` |
| `async_llm_sampler_workers` | `2` |
| `async_llm_queue_capacity` | `4` |
| `async_generation_window` | `1` |

### Evaluation

| Field | Default |
|---|---|
| `num_inspirations` | `3` |
| `eval_timeout_sec` | `10.0` |
| `validator_env_allowlist` | `[]` |
| `validator_network_policy` | `'host'` |
| `external_command_policy` | `default_external_command_policy()` |
| `evaluator_artifact_include` | `[]` |
| `evaluator_artifact_exclude` | `[]` |
| `evaluator_artifact_max_files` | `20` |
| `evaluator_artifact_max_bytes` | `1000000` |
| `evaluator_artifact_redact_secrets` | `True` |
| `evaluator_data_include` | `[]` |
| `evaluator_data_exclude` | `[]` |
| `evaluator_output_max_chars` | `20000` |
| `evaluator_stdin_text` | `None` |
| `evaluator_stdin_file` | `None` |

### Search, selection and mutation

| Field | Default |
|---|---|
| `explore_ratio` | `0.3` |
| `parent_selection_strategy` | `'mixed'` |
| `visit_balanced_offspring_alpha` | `1.0` |
| `visit_balanced_rank_exponent` | `1.0` |
| `crossover_probability` | `0.0` |
| `novelty_rejection_mode` | `'off'` |
| `invalid_program_retention` | `'history_only'` |
| `sampling_eligibility_scope` | `'archive_retained'` |
| `novelty_similarity_threshold` | `0.95` |
| `novelty_max_comparisons` | `64` |
| `inspiration_strategy` | `'mixed'` |
| `resurface_feedback_name` | `None` |
| `resurface_descriptor_name` | `None` |
| `mutation_mode` | `'full'` |
| `adaptive_mutation_full_max_chars` | `2000` |
| `adaptive_mutation_full_max_files` | `1` |
| `adaptive_mutation_full_max_evolve_blocks` | `1` |
| `adaptive_mutation_task_preference` | `'auto'` |
| `adaptive_mutation_failure_switch_count` | `2` |
| `initial_program_validity_policy` | `'permissive_baseline'` |
| `seed_idea_origins` | `[]` |
| `seed_island_assignment` | `'admission_round_robin'` |

### Candidate size caps and stages

| Field | Default |
|---|---|
| `max_candidate_workspace_files` | `256` |
| `max_candidate_file_chars` | `1000000` |
| `max_candidate_total_chars` | `2000000` |
| `max_candidate_static_file_bytes` | `2000000` |
| `max_candidate_total_static_bytes` | `10000000` |
| `candidate_language_runners` | `[]` |
| `candidate_build_systems` | `[]` |
| `eval_stages` | `[]` |

### Prompt

| Field | Default |
|---|---|
| `prompt_variants` | `[]` |
| `prompt_variant_semantic_policy` | `'alphaevolve'` |
| `prompt_format_options` | `{}` |
| `prompt_context_mode` | `'default'` |
| `semantic_delta_max_entries` | `4` |
| `prompt_max_chars` | `None` |
| `prompt_max_estimated_tokens` | `None` |
| `prompt_artifact_content_mode` | `'excerpt'` |
| `prompt_artifact_content_max_bytes` | `4096` |
| `prompt_artifact_content_max_chars` | `1000` |
| `mutation_prompt_retention_mode` | `'redacted'` |
| `explicit_context_retention_mode` | `'redacted'` |
| `quarantine_snapshot_retention_mode` | `'redacted'` |
| `prompt_reward_mode` | `'absolute'` |
| `prompt_reward_bounds` | `[0.0, 1.0]` |
| `prompt_explore_coeff` | `1.0` |
| `meta_prompt_interval` | `0` |
| `capture_proposal_metadata` | `False` |
| `prompt_example_guard_mode` | `'warn'` |
| `prompt_guard_examples` | `[]` |
| `prompt_holdout_labels` | `[]` |

### Population, islands and MAP-Elites

| Field | Default |
|---|---|
| `n_islands` | `5` |
| `migration_interval` | `25` |
| `migration_ratio` | `0.1` |
| `migration_topology` | `'ring'` |
| `migration_stagnation_generations` | `0` |
| `map_elites_bins` | `10` |
| `map_elites_complexity_max_chars` | `100000` |
| `map_elites_descriptor_mode` | `'default'` |
| `map_elites_descriptor_axes` | `['performance', 'complexity', 'diversity']` |
| `elite_archive_size` | `50` |
| `archive_replacement_policy` | `'scalar'` |
| `parsimony_tiebreaker` | `False` |
| `pareto_cell_front_size` | `8` |
| `pareto_epsilon` | `0.0` |
| `retain_candidate_workspaces` | `False` |
| `workspace_retention_policy` | `'all'` |

When `parsimony_tiebreaker` is true, scalar cells break equal selection keys
by preferring fewer AST nodes, then fewer effective lines. If either program's
bounded size is unavailable, the incumbent stays. Other replacement policies
are unaffected. Enabled snapshots record the setting and require it on restore;
older snapshots without the setting are treated as disabled.

### LLM backends and limits

| Field | Default |
|---|---|
| `backends` | `[{'type': 'codex', 'model': 'gpt-5.6-luna', 'reasoning_effort': 'high'}]` |
| `ensemble_explore_coeff` | `1.0` |
| `ensemble_strategy` | `'ucb1'` |
| `llm_max_retries` | `0` |
| `llm_max_call_attempts` | `1` |
| `llm_fallback` | `False` |
| `llm_max_response_chars` | `100000` |
| `llm_call_history_max` | `500` |
| `llm_call_timeout_sec` | `None` |
| `provider_response_retention_mode` | `'hash_only'` |
| `provider_error_retention_mode` | `'redacted'` |
| `max_llm_calls` | `3` |
| `max_llm_provider_attempts` | `3` |
| `max_llm_tokens` | `None` |
| `max_llm_cost_microusd` | `None` |
| `max_llm_seconds` | `None` |
| `llm_role_call_limits` | `{}` |
| `llm_role_provider_attempt_limits` | `{}` |
| `llm_role_token_limits` | `{}` |
| `llm_role_cost_microusd_limits` | `{}` |
| `llm_role_seconds_limits` | `{}` |
| `llm_reward_accounted_roles` | `['mutation']` |
| `llm_role_scheduler_scope` | `'shared'` |
| `llm_role_backend_indices` | `{}` |
| `llm_role_failure_quarantine_after` | `{}` |
| `llm_role_routes` | `{}` |
| `llm_prompt_roles` | `{}` |

### Run identity and output

| Field | Default |
|---|---|
| `log_dir` | `'runs/'` |
| `problem_name` | `'unnamed'` |
| `run_id` | a fresh `uuid4().hex` |
| `run_collision_policy` | `'fail'` |
| `seed` | `42` |
| `run_profile` | `None` |
| `compute_budget` | `None` |

## Allowed values

| Field | Allowed values |
|---|---|
| `parent_selection_strategy` | `mixed`, `exploit`, `explore`, `metric`, `frontier`, `lineage`, `novelty`, `recency`, `visit_balanced` |
| `inspiration_strategy` | `mixed`, `random`, `selection`, `metric`, `frontier`, `lineage`, `novelty`, `recency`, `metric_diverse` |
| `mutation_mode` | `diff`, `full`, `adaptive` |
| `adaptive_mutation_task_preference` | `auto`, `diff`, `full` |
| `initial_program_validity_policy` | `permissive_baseline`, `alphaevolve_strict` |
| `seed_island_assignment` | `admission_round_robin`, `seed_index_modulo` |
| `validator_network_policy` | `host`, `deny` |
| `prompt_variant_semantic_policy` | `alphaevolve`, `compatibility` |
| `prompt_context_mode` | `default`, `semantic_delta` |
| `prompt_artifact_content_mode` | `excerpt`, `bounded_file`, `off` |
| `mutation_prompt_retention_mode`, `explicit_context_retention_mode`, `quarantine_snapshot_retention_mode` | `full`, `redacted`, `hash_only`, `off` |
| `prompt_reward_mode` | `absolute`, `improvement` |
| `migration_topology` | `ring`, `star`, `hypercube`, `all_to_all` |
| `map_elites_descriptor_mode` | `default`, `ast_structural` |
| `workspace_retention_policy` | `all`, `elites_and_ancestors`, `elites_only` (anything but `all` needs `retain_candidate_workspaces: true`) |
| `ensemble_strategy` | `ucb1`, `throughput_depth`, `sliding_ucb`, `thompson`, `lane_schedule` |
| `llm_role_scheduler_scope` | `shared`, `role_scoped` |
| `run_collision_policy` | `fail`, `overwrite` |

In `config.yaml` or Python `Config` (not the CLI choice list),
`inspiration_strategy` also accepts four history queries:

- `resurface_metric` interleaves normalized objective rankings, primary first.
- `resurface_novelty` ranks the insertion-time `diversity` coordinate, or the
  axis named by `resurface_descriptor_name`.
- `resurface_feedback` requires `resurface_feedback_name` and uses only existing
  successful scores from that grader. It does not request new feedback.
- `resurface_lineage` ranks programs from the parent’s root lineage.

These queries exclude the parent, failures and invalid or gate-rejected rows,
then collapse local evaluation reuses among the rows matching each query.
They prefer the original when it matches, otherwise the matching reuse with
the smallest program ID. An eligible reuse of an excluded parent can therefore
appear. Interleaved metric rankings include at most one representative per
local evaluation. The queries return at most 256 distinct programs.
A valid program need not have won its cell unless `sampling_eligibility_scope`
is `cell_occupants`. Missing scores or coordinates do not trigger a fallback.
The saved `inspiration_selection.sampling_decision` describes the ranked draw
before any prompt filtering or truncation.

In `default` mode, `map_elites_descriptor_axes` must name exactly three axes.
Besides the built-in names, `metric:NAME` and `evaluation_metadata:NAME` axes
are accepted.

Set `map_elites_descriptor_mode: ast_structural` and leave the axes at their
defaults to use `ast_control_flow`, `ast_recursion_comprehensions` and
`ast_vocabulary`. These fixed coordinates depend only on the primary Python
source. Unparseable source is rejected as `missing_fixed_descriptor`. For
`novelty` sampling and the novelty step of `mixed` inspirations, programs rank
by mean distance to their nearest eligible neighbors (up to 15) in this space.
The ranking can change as the pool changes; the coordinates do not.

`async_generation_window` above 1 needs `async_candidate_evaluation` or
`async_llm_sampling`.

## Nested blocks

- `backends`: see [backends](backends.md).
- `llm_role_routes`: per-role routes (type `dict[str, dict]`); see
  [backends](backends.md#per-role-routes).
- `eval_stages`: see [problem format](problem-format.md#evaluation-stages) and
  [evaluation cascade](evaluation-cascade.md).
- `external_command_policy`: applies to `candidate_runner` stages only; see
  [external command policy](external-command-policy.md).
- `compute_budget`: normalized but not yet used by a run; see
  [compute-budget configuration](compute-budget-config.md).

## Environment variables

LibreEvolve reads credentials only from variables a backend names
(`api_key_env`), plus the documented provider defaults (`OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `GEMINI_API_KEY` or `GOOGLE_API_KEY`, `OPENAI_BASE_URL`,
`OLLAMA_HOST`) and the Codex home overrides described in
[backends](backends.md#credentials). Values never appear in run artifacts.
