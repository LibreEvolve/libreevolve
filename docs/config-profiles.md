# Config profiles and API key references

Engineering preview. `libreevolve.core.config_profiles` (#308) loads standalone
YAML config profiles and layers them over a problem's own `config.yaml`.

## Layering

Effective config = problem `config.yaml` < profile < `--backend` < explicit CLI
limit flags. A key set in a later layer replaces the earlier value whole;
`backends` lists are never merged element by element. With no profile,
backend or flag, the effective config equals `config.yaml`, so default and
`alpha init` configs are unchanged.

`--backend TYPE[:MODEL]` expands to one backend: `codex` selects the validated
`gpt-5.6-luna`/`high` lane; other types need a model (`openai:gpt-4.1`,
`ollama:llama3.1`). `--api-key-env NAME` adds an env var reference for
`openai` and `anthropic`. The result still passes `Config` and backend-registry
validation. Custom backends must be declared in a profile.

## CLI

`libreevolve run`, `libreevolve doctor` and `libreevolve alpha doctor` accept:

```bash
libreevolve run TASK --config openai-profile.yaml
libreevolve run TASK --backend openai:gpt-4.1 --api-key-env OPENAI_API_KEY
libreevolve doctor TASK --config openai-profile.yaml
```

`--api-key-env` takes the variable's *name* and needs `--backend`. When a
flag is used, the manifest's `provenance.config` record gains `profile`
(file name, sha256, bytes) and/or `backend_override` (type, model, env var
name); without the flags it is unchanged. The task's `config.yaml` is always
scanned for literal credentials.

## Credentials

Keys never live in config. Name the environment variable that holds the key:

```yaml
backends:
  - type: openai
    model: gpt-4.1
    api_key_env: OPENAI_API_KEY
```

The Codex lane authenticates through the Codex CLI's own OAuth login
(`auth_name`), the supported credential helper. Profiles and `config.yaml`
layers are rejected when any key names a literal credential (`api_key`,
`token`, `password`, `authorization`, `*_api_key`, ...) or any string looks
like a secret; budget fields such as `max_tokens` are unaffected. Errors name
the field path, never the value. `credential_env_references()` reports each
referenced variable and whether it is set, never its value.

Offline tests in `tests/core/test_config_profiles.py` set fake sentinel values
and check they never appear in `manifest.json`, `llm_calls.jsonl`, other run
artifacts, redacted provider errors, or `repr`/`str` of the config. Exceptions
an adapter does not classify as provider failures propagate unchanged; see the
adapter modules for their own redaction.
