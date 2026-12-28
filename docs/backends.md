# LLM backends

Engineering preview. The validated lane is the Codex CLI with OAuth, model
`gpt-5.6-luna` and `high` reasoning. It is the only lane with documented live
evidence. The other built-in backends exist in code and are tested offline
with fake SDKs only; nothing here claims a live run with them. Subscription
and API charges may remain unknown.

## Built-in types

`libreevolve.llm.backend_registry.builtin_backend_registry()` lists five
types:

| `type` | Class | Extra | Credentials |
|---|---|---|---|
| `codex` | `libreevolve.llm.codex_cli:CodexCLIBackend` | none | Codex CLI OAuth login |
| `openai` | `libreevolve.llm.openai:OpenAIBackend` | `providers` | Environment variable |
| `anthropic` | `libreevolve.llm.anthropic:AnthropicBackend` | `providers` | Environment variable |
| `gemini` | `libreevolve.llm.gemini:GeminiBackend` | `providers` | Environment variable |
| `ollama` | `libreevolve.llm.ollama:OllamaBackend` | `providers` | None (local server) |

Provider SDKs are optional (`pip install "libreevolve[providers]"`) and are
imported only when a backend is built, so the Codex lane, `import libreevolve`
and the offline test suite never need them.

## Declaring backends

`backends` in `config.yaml` (or a `--config` profile) is an ordered list. The
default, when nothing sets it, is:

```yaml
backends:
  - type: codex
    model: gpt-5.6-luna
    reasoning_effort: high
```

`libreevolve init` writes a fuller bounded Codex entry. Its shape, from
`libreevolve.alpha.alpha_config()`:

```yaml
backends:
  - type: codex
    model: gpt-5.6-luna
    cwd: DEST/.codex-alpha-workspace
    sandbox: read-only
    timeout_sec: 180
    reasoning_effort: high
    auth_name: current
    ignore_user_config: true
    ignore_rules: true
    ephemeral: true
    output_json_field: program
    disable_features: [shell_tool]
    approval_policy: never
```

Every entry accepts the common keys `type`, `model`, `max_tokens`, `cost`,
`cost_usd_per_million_tokens`, `prompt_max_estimated_tokens`,
`context_window_tokens`, `reserved_output_tokens`, `latency`, `depth` and
`role`. Each type adds its own keys:

| `type` | Type-specific keys |
|---|---|
| `codex` | `cwd`, `sandbox`, `timeout_sec`, `reasoning_effort`, `transcript_dir`, `codex_home`, `auth_name`, `auth_homes`, `auth_registry_path`, `profile`, `approval_policy`, `ignore_user_config`, `ignore_rules`, `ephemeral`, `output_json_field`, `enable_features`, `disable_features` |
| `openai` | `reasoning_effort`, `api_mode`, `temperature`, `top_p`, `stop`, `seed`, `timeout_sec`, `base_url`, `organization`, `project`, `api_key_env`, `provider_max_retries`, `retry_base_delay_sec`, `retry_max_delay_sec` |
| `anthropic` | `temperature`, `top_p`, `stop`, `timeout_sec`, `provider_max_retries`, `retry_base_delay_sec`, `retry_max_delay_sec`, `api_key_env` |
| `gemini` | `model_lane`, `api_version`, `timeout_sec`, `temperature`, `top_p`, `stop`, `seed`, `provider_max_retries`, `retry_backoff_sec` |
| `ollama` | `host`, `temperature`, `top_p`, `stop`, `seed`, `num_ctx`, `keep_alive`, `timeout_sec`, `provider_max_retries`, `retry_backoff_sec` |

Unknown keys are rejected. Code-only objects (`client`, `sleep`, `environ`,
`rng`, a raw Gemini `api_key`, Ollama `headers`) are never read from config.

From the CLI, `--backend TYPE[:MODEL]` replaces the list with one backend, and
the repeatable `--backends TYPE[:MODEL]` replaces it with several. `codex`
alone selects the validated lane; other types need a model, for example
`--backend openai:MODEL_ID`. See [config profiles](config-profiles.md) for
layering and `--api-key-env`.

## Engineering-preview rules

`Config.validate()` enforces these rules, including under
`libreevolve doctor --offline`:

- A `codex` backend must use `gpt-5.6-luna` with `reasoning_effort: high`, and
  may not set `cost_usd_per_million_tokens`.
- Runs need explicit `max_evaluations`, `max_runtime_seconds`, `max_llm_calls`
  and `max_llm_provider_attempts` limits.
- Token and dollar caps (`max_llm_tokens`, `max_llm_cost_microusd` and their
  per-role forms) are refused, because subscription charges are unknown. A
  limit LibreEvolve cannot measure would be a false promise.
- An `ollama` backend must set `host` to `localhost` or a loopback IP address.
  The check is syntactic; it does not prove where traffic goes. See the
  [local Ollama route](operations/local-ollama-route.md).
- An `openai` `base_url` must be an `http` or `https` URL without credentials,
  query or fragment. It has no loopback restriction.

## Credentials

Keys never go in config. Name the environment variable instead:

```yaml
backends:
  - type: openai
    model: MODEL_ID
    api_key_env: OPENAI_API_KEY
```

`api_key_env` must be an upper-case variable name. Literal credential keys and
secret-looking values in any config layer are rejected, and errors name the
field, never the value. When `api_key_env` is omitted, the OpenAI backend reads
`OPENAI_API_KEY`. Gemini has no `api_key_env` key; it reads `GEMINI_API_KEY`
or `GOOGLE_API_KEY` from the environment.

The Codex backend uses the Codex CLI's own OAuth login. It resolves a Codex
home from `codex_home`, then `auth_name` (through
`LIBREEVOLVE_CODEX_AUTH_<NAME>_HOME`, `auth_homes`, or the registry file at
`~/.codex/libreevolve_auths.json`), then the registry's current entry, and
otherwise the process environment. When a home is resolved, the child process
gets `CODEX_HOME` and does not inherit `OPENAI_API_KEY`.

## Codex process and cancellation

`CodexCLIBackend` runs `codex exec` with `--model`, `--sandbox`, `--cd`,
`--json` and the prompt on standard input. The constructor's `sandbox` default
is `read-only`. On a timeout, cancellation or exit, the backend kills the whole
process tree (`os.killpg` on POSIX, `taskkill /T /F` on Windows). Stopping the
local process does not prove that remote billing stopped.

## Selection, retries and fallback

`libreevolve.llm.ensemble.build_llm(config)` builds an `LLMEnsemble`. There
are no static weights: a bandit picks a backend for each call.
`ensemble_strategy` is one of `ucb1` (default), `throughput_depth`,
`sliding_ucb`, `thompson` or `lane_schedule`.

| Config field | Effect |
|---|---|
| `llm_max_retries` | Retries on the same backend (default `0`, at most 10) |
| `llm_fallback` | Try other configured backends after a failure (default `false`) |
| `llm_max_call_attempts` | Cap on original, retry and fallback attempts per call (default `1`) |
| `llm_call_timeout_sec` | Per-call timeout; `null` calls the backend directly |
| `max_llm_calls` | Run-wide cap on LLM calls |
| `max_llm_provider_attempts` | Run-wide cap on provider attempts |

A backend's own `provider_max_retries` (default 2) is a separate,
adapter-level retry. When a call times out, backends with
`generate_cancellable` (Codex) are cancelled; for others the timed-out worker
thread may keep running, and the call record says so.

Each call is recorded in the run's `llm_calls.jsonl`: role, backend,
strategy, prompt size and SHA-256, output SHA-256, attempt indices, status,
latency, a redacted error, and cost-estimate status. Provider output is kept
as a hash by default (`provider_response_retention_mode: hash_only`). See
[run artifacts](run-artifacts.md).

## Per-role routes

`llm_role_routes` (default `{}`) gives a role family its own route through
the configured backends. Its keys are the roles `mutation`, `critique`,
`feedback`, `meta_prompt` and `planner`; a label such as
`feedback:correctness` uses the `feedback` route. Each route accepts:

| Key | Meaning |
|---|---|
| `backends` | Indices into `backends` that this role may use |
| `weights` | Optional positive sampling weights, one per listed backend |
| `fallback` | Optional fallback switch for this role |
| `max_calls` | Optional call cap for this role |

```yaml
llm_role_routes:
  mutation:
    backends: [0]
  feedback:
    backends: [0]
    fallback: false
    max_calls: 2
```

A route without `weights` uses the ensemble's bandit selection over its
backends. With `weights`, selection is a deterministic seeded draw. Draw
counters and selection counts are saved in the ensemble's scheduler state and
restored on resume. A role without a route keeps the shared ensemble
behaviour. A role cannot be configured in both `llm_role_routes` and
`llm_role_backend_indices`; `libreevolve.llm.role_routing` validates the
block.

Current limits:
- Nothing in the run loop calls the `planner` or `critique` role yet, so these
  routes have no effect on the loop.
- The manifest's config summary does not list the routes.
- Prompt-token-counter discovery for the mutation role uses
  `llm_role_backend_indices`, not the mutation route.

Routing is tested offline with scripted fake backends. That shows which
backends each role can reach. It is not evidence about how different live
models behave.

## Preflight and doctor

`libreevolve run` and `resume` build the backends before the run starts,
without sending a request. `libreevolve doctor PROBLEM_DIR` checks the
configuration and evaluator. Without `--offline` it also checks local
credentials: `codex login status` for Codex, and the named environment
variable for the API providers. With `--offline`, no credential or provider
check runs.

## Custom backends

`type: custom` with `import_path: "package.module:Class"` and JSON-safe
`kwargs` is parsed by the registry, which imports nothing at parse time. A
custom backend is built only when its exact path is on a caller-supplied
allowlist. `Config` has no allowlist field, so a config-driven run cannot use
a custom backend today, and `doctor` refuses one. A config-level opt-in is
planned work; see the [roadmap](roadmap.md).
