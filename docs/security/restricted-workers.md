# Restricted candidate workers

Engineering preview. `libreevolve.core.restricted_worker` launches a candidate
in a fresh local child process with every restriction the host supports. It
is **not a security sandbox**: there is no seccomp filter, no filesystem
namespace, and no defence against kernel or native-code escapes. The candidate
can still read any file the invoking user can read. Use the digest-pinned
`oci_container_v1` environment when you need stronger isolation.

## Layers by platform

Each launch returns a `libreevolve.restricted_worker_isolation.v1` record. It
names every layer below with its status on that launch: `active`,
`unavailable`, `not_applicable` or `not_configured`. The child reports the
layers it actually applied over a private status pipe (a status file on
Windows), so the record is not just the request.

| Layer | Linux | macOS | Windows |
|---|---|---|---|
| `network_namespace` | `unshare(CLONE_NEWUSER\|CLONE_NEWNET)` when unprivileged user namespaces are allowed | unavailable | unavailable |
| `seccomp_filter` | unavailable (not attempted) | unavailable | unavailable |
| `python_socket_guard` | Python targets only; defence in depth, bypassable | same | same |
| `rlimit_cpu` | `RLIMIT_CPU` (SIGXCPU) | `RLIMIT_CPU` | not applicable |
| `rlimit_address_space` | `RLIMIT_AS` | unavailable (not enforced) | not applicable |
| `rlimit_open_files` | `RLIMIT_NOFILE` | `RLIMIT_NOFILE` | not applicable |
| `rlimit_processes` | `RLIMIT_NPROC`, only when configured | same | not applicable |
| `rlimit_file_size` | `RLIMIT_FSIZE` | `RLIMIT_FSIZE` | not applicable |
| `windows_job_object` | not applicable | not applicable | kill-on-close job with per-process CPU time, memory and active-process limits |
| `output_cap`, `wall_timeout` | parent-enforced | parent-enforced | parent-enforced |
| `environment_scrub`, `private_tmpdir` | always | always | always |

`RLIMIT_NPROC` counts processes per real uid. Inside the private user
namespace it counts only the worker's processes (`scope:
private_user_namespace`). Without that namespace it counts every process the
user owns (`scope: all_processes_of_real_uid`), so it is off by default.

The environment keeps only a small allowlist (`PATH`, locale and the variables
Windows needs to start a process) plus names the caller allowlists. A kept
variable whose name or value looks like a credential is still dropped. `HOME`,
`TMPDIR`, `TEMP` and `TMP` point at a private `0700` directory, which is also
the default working directory and is removed afterwards.

`require_network_isolation=True` fails closed: if the kernel network layer is
not active, the candidate never starts and the result carries
`restricted_worker_network_isolation_unavailable`. The Python socket guard
never satisfies it.

## Typed failure reasons

`restricted_worker_cpu_time_exceeded`, `restricted_worker_memory_exceeded`,
`restricted_worker_output_exceeded`, `restricted_worker_file_size_exceeded`,
`restricted_worker_open_files_exceeded`,
`restricted_worker_process_limit_exceeded`, `restricted_worker_network_denied`,
`restricted_worker_network_isolation_unavailable`,
`restricted_worker_wall_timeout`, `restricted_worker_spawn_error` and
`restricted_worker_nonzero_exit`.

Python targets (`launch_restricted_python`) report memory, open-file, process
and file-size limits exactly. For other executables these reasons come from
the exit signal or recognisable stderr text, so treat them as best effort.

## Candidate runner

A build system can select it with:

```yaml
execution_environment:
  type: host_restricted_v1
  network: none
  require_network_isolation: false
  cpu_seconds: 60
  memory_mb: 2048
  max_open_files: 256
  max_processes: null
  max_file_mb: 256
  max_output_mb: 8
```

Each build and runner process record then carries an optional `isolation`
field, and a crossed limit becomes the stage's `failure_reason`. Strict
untrusted mode still refuses this environment because it runs on the host.

## Offline verification

```bash
pytest tests/security/test_isolated_workers.py --tb=short
```

The tests launch real subprocesses and use only a loopback listener owned by
the test. A layer the host cannot provide is skipped with the probe's reason.
