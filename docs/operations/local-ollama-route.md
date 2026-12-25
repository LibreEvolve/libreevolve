# Configuring a local Ollama route

This page describes how an authorized operator would point a run at a
**local** Ollama server. It is configuration guidance only. Nothing here has
been run against a real Ollama server by this project: the Ollama adapter,
the config path and the CLI path are tested offline with fake SDKs and
blocked sockets. No live evidence is claimed. Issue #279's end-to-end
demonstration stays a mocked, offline test. A real local run is a separate,
explicitly authorized step for the person who owns the machine.

## What config accepts

`Config.backends` (and `backends` in a task's `config.yaml`) accepts one or
more entries of any registered provider type: `codex`, `openai`, `anthropic`,
`gemini` and `ollama`. An Ollama entry must:

- set `host` explicitly. Config refuses an Ollama entry without `host`, so
  an `OLLAMA_HOST` environment variable cannot silently redirect a run.
- use a loopback `host`: `localhost`, a `127.0.0.0/8` address or `[::1]`,
  with an `http` or `https` scheme and no credentials, query or fragment.
  Remote Ollama hosts are refused. The check is syntactic only: validation
  opens no connection and does no name lookup.
- leave out `headers`. Header values are never accepted from config,
  because they cannot be recorded safely in a manifest.

Other accepted Ollama fields come from the backend registry:
`max_tokens`, `temperature`, `top_p`, `stop`, `seed`, `num_ctx`,
`keep_alive`, `timeout_sec`, `provider_max_retries`, `retry_backoff_sec`,
plus the common `cost`, `latency`, `depth`, `role`,
`cost_usd_per_million_tokens`, `prompt_max_estimated_tokens`,
`context_window_tokens` and `reserved_output_tokens`.

## Example `config.yaml` fragment

Start from `libreevolve alpha init <task> --model gpt-5.6-luna`, keep its run
limits, and replace `backends`:

```yaml
max_generations: 1
max_evaluations: 4
max_llm_calls: 3
max_llm_provider_attempts: 3
backends:
  - type: ollama
    model: llama3.1          # a model already pulled into the local server
    host: http://localhost:11434
    num_ctx: 8192
    temperature: 0.2
    provider_max_retries: 0
```

The Ollama Python client is part of the optional `[providers]` extra:

```bash
py -3.12 -m pip install -e ".[providers]"
```

Then `libreevolve run <task>` builds the backend through
`libreevolve/llm/backend_registry.py`. Each call's ledger row in
`llm_calls.jsonl` records `backend_name` as `ollama/<model>` and
`client_context.host` as the configured host. Inspect those rows to confirm
which provider a run actually used.

## Boundaries

- `libreevolve alpha doctor <task>` accepts this route, alone or in an
  ensemble. It validates the config and the evaluator contract. Without
  `--offline` it also re-applies the syntactic loopback check to each Ollama
  `host`. It opens no connection, does no name lookup and imports no Ollama
  client, so it cannot tell whether the server is running or the model is
  pulled. A remote `host` is refused, with or without `--offline`. Passing
  doctor is not live evidence: model access stays unverified until a real
  request succeeds.
- For `openai`, `anthropic` and `gemini` entries, doctor (without
  `--offline`) checks only that the API-key environment variable is set
  (`api_key_env`, or the provider's default). It never prints the value.
  Codex OAuth checks and Codex subscription/cost notes appear only when a
  `codex` backend is configured.
- The project downloads no models and starts no server. Pulling a model and
  running `ollama serve` are the operator's own actions.
- A local server may still be unreachable or slow. The adapter turns that
  into a typed transport or timeout failure in the run's failure records. It
  does not retry beyond `provider_max_retries`.
- Local subprocess execution of candidates is not a security sandbox. Using a
  local model changes none of the evaluator or holdout boundaries in
  [safety](../safety.md).
- A `custom` backend entry builds only when the calling Python code passes
  its exact `module:Class` path in `custom_backend_allowlist`. Config cannot
  supply that allowlist.
