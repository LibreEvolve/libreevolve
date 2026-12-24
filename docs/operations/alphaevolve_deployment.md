# Deployment run profiles and config lint

**Engineering preview.** A run profile is an explicit, named deployment
posture. Declare it in a problem's `config.yaml`:

```yaml
run_profile: local-strict
```

`Config.validate()` lints the config under that profile before any run
directory, evaluator or provider subprocess exists, and raises
`ProfileLintError` (a `ConfigError`) when the profile rejects it. When
`run_profile` is omitted, no profile is enforced, and the manifest says so.

## Profiles

| Profile | Host | Blocks launch on |
| --- | --- | --- |
| `local-preview` | single machine | `error` findings only. Warnings are recorded. |
| `local-strict` | single machine | any finding (fails closed) |
| `distributed-strict` | multiple hosts | always: distributed execution is unavailable in this preview |

`distributed-strict` exists so that a distributed deployment is rejected by
name (`PL001`) rather than silently running locally.

## Lint codes

Codes are stable and never reused. Findings are sorted by severity (errors
first), then code, then field, so the same config always gives the same report.

| Code | Severity | Field | Meaning |
| --- | --- | --- | --- |
| `PL001` | error | `run_profile` | Distributed host requested |
| `PL101` | warning | `validator_network_policy` | Validators inherit host network (`host`). `deny` blocks only Python sockets. |
| `PL102` | warning | `evaluator_artifact_redact_secrets` | Evaluator artifacts kept without redaction |
| `PL103` | warning | `*_retention_mode` | `full` retention of prompts, context, snapshots or provider text |
| `PL104` | warning | `validator_env_allowlist[i]` | An allowlisted variable name looks credential-bearing |
| `PL105` | warning | `run_collision_policy` | `overwrite` may replace an existing run |
| `PL201` | warning | `backends[i].sandbox` | Provider sandbox not declared `read-only` |
| `PL202` | error | `backends[i].sandbox` | `danger-full-access` provider sandbox |
| `PL203` | warning | `backends[i].approval_policy` | Approval policy other than `never` |
| `PL204` | warning | `llm_fallback` | Provider fallback enabled |
| `PL301` | warning | `max_evaluator_seconds` | No run-wide evaluator wall-clock cap |
| `PL302` | warning | `max_evaluator_subprocess_attempts` | No run-wide evaluator subprocess cap |
| `PL401` | warning | `map_elites_descriptor_axes[i]` | A `candidate_metadata:` axis lets candidate-authored data steer archive placement |

A config that passes `local-strict` sets `validator_network_policy: deny`,
both evaluator caps, and a backend with `sandbox: read-only` and
`approval_policy: never`. It also keeps the default redaction and retention
modes.

## Manifest record

`manifest.json` records the declared profile at `config.run_profile`, and
the full lint report at `policies.run_profile_lint`, using schema
`libreevolve.run_profile_lint.v1`. The report holds the profile, the
`passed`/`rejected` status, the enforcement rule and every finding,
including warnings that the preview profile allowed. An undeclared profile
is recorded with status `not_declared`.

## Linting without launching

```bash
python -m libreevolve.offline_profile_lint --config path/to/config.yaml --run-profile local-strict
```

The command prints the JSON report. It exits `0` when the profile would
accept the config and `1` when it would reject it or the config is invalid.
`--run-profile` overrides any `run_profile` in the file. The older
`fictional-profile-v1` check (`<profile.json> --sha256 <digest>`) is
unchanged; see [offline-profile-lint.md](offline-profile-lint.md).

## Boundaries

- Lint is static. It does not inspect the host, prove that an OS or container
  sandbox exists, or verify network isolation. Local subprocess execution is
  not a security sandbox.
- `Config` accepts one or more backends of any registered provider type
  (`codex`, `openai`, `anthropic`, `gemini`, `ollama`). A Codex entry must
  still be the `gpt-5.6-luna`/`high` lane, an Ollama entry needs an explicit
  loopback `host`, and a `custom` entry builds only with a caller-supplied
  allowlist that config cannot set. The non-Codex adapters are tested
  offline with fake SDKs only. Lint does not add dollar caps or claims about
  remote billing.
- Async controllers, fuzzy diff matching and plugins have no `config.yaml`
  fields on this branch, so they are out of lint scope until they do.
