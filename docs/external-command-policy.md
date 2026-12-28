# External command policy

Engineering preview. `Config.external_command_policy` declares which host
commands a `candidate_runner` evaluation stage may launch. It is a
Python-level authorization check, **not a security sandbox**.

## Shape

The policy is one top-level config block; it cannot be set per stage. The
default, from
`libreevolve.core.external_command_policy.default_external_command_policy()`:

```yaml
external_command_policy:
  schema: libreevolve.external_command_policy.v1
  version: 1
  mode: allow
  command_allowlist: []
  path_allowlist: []
  allow_shell: false
  max_children: 32
  child_timeout_sec: null
  cpu_seconds: null
  memory_bytes: null
  max_telemetry_events: 128
```

`normalize_external_command_policy()` merges a supplied mapping over this
default, rejects unknown keys and raises `ExternalCommandPolicyError`:

- `mode` is `allow` or `deny`.
- Allowlist entries are non-empty strings of at most 512 characters, without
  control characters.
- `max_children` is an integer from 1 to 4096; `max_telemetry_events` from 1
  to 1024.
- `child_timeout_sec` is `null` or a number above 0 and at most 86400.
- `cpu_seconds` is `null` or a positive integer up to 86400; `memory_bytes`
  is `null` or a positive integer up to 2^40.
- Aliases are accepted: `commands`, `paths`, `timeout_sec`, `max_processes`,
  `max_cpu_seconds`, `max_memory_bytes`, `telemetry_max_events`.

## What a run enforces

Only `mode: candidate_runner` stages apply the policy. Before each host
command the candidate runner checks, in order:

1. `mode: deny` refuses every command (`policy_denied`).
2. A non-empty `command_allowlist` must match the executable's basename by
   glob (`command_not_allowlisted`).
3. A non-empty `path_allowlist` must match the executable's resolved path by
   glob (`path_not_allowlisted`).

`child_timeout_sec` caps each command's timeout. A blocked command fails the
stage as `candidate_runner_command_blocked`. The policy is also part of the
evaluation-cache identity, so changing it invalidates cached results.

```yaml
external_command_policy:
  mode: allow
  command_allowlist: [cc, gcc]
  child_timeout_sec: 30
```

## Internal artifact dispatch

`dispatch_artifact_operation()` is an offline, opt-in boundary for a trusted
caller mediating one artifact operation. Its role, artifact kind, operation,
path, problem directory and callback must be bound by that caller to the actual
operation; worker-supplied classifications are not authority. Unknown values
are denied before the callback. The matrix is:

| Role | Editable workspace | Verifier inputs | Budget state | Sealed evidence |
| --- | --- | --- | --- | --- |
| Candidate | read, write | denied | denied | denied |
| Verifier | read | read | read | read |
| Controller | read, write | read, write | read, write | read |

Candidate requests also use `require_public_paths()` to reject paths resolving
into the problem's `held_out/` directory, including symlink and `..` aliases.
Missing components are allowed so candidates can create public files. A symlink
loop or other resolution error on either the requested path or the held-out
root denies the request before the callback runs.
Denial messages contain no path or protected content. Callers must classify
artifacts correctly and keep the operation bound to the checked path. Hard links,
copies and concurrent path changes are not detected by this path check. Other
evidence-partition isolation checks have separate responsibilities.

No production run path currently invokes this artifact dispatcher. It does not
interpose filesystem calls: direct host filesystem access remains possible,
and this is not a security sandbox.

## Not enforced today

- `external_validator` and `embedded_evaluate` stages ignore the policy, so
  `validate.py` can launch any process the host allows.
- On the `candidate_runner` path, `allow_shell`, `max_children`,
  `cpu_seconds`, `memory_bytes` and `max_telemetry_events` are validated but
  not enforced.
- `install_external_command_policy()` provides an in-process interposition
  layer over `subprocess`, `os.spawn*`, `os.exec*` and `ctypes` loaders, with
  bounded telemetry that keeps basenames and hashes rather than paths. No run
  path installs it yet; it has offline tests only.

Even where enforced, this is a check of the commands LibreEvolve itself
launches. Native code, direct system calls and references captured before a
check are outside it. It does not provide filesystem, network, CPU or memory
isolation. Use trusted problems only.
