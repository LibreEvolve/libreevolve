# AlphaEvolve threat model: untrusted code, evaluator, verifier and agents

Status: **engineering preview**. This document describes what the code on
`main` does today. It is not a promise of isolation. The default evaluator
boundary is a local host subprocess, which is **not a security sandbox**. Read
[safety and scope](../safety.md) first.

Every threat below maps to one of two things. Either it maps to a control that
exists in the code, named as `module:Symbol`. Or it maps to an open gap
(`G<n>`) that the project has not closed. `tests/test_agents_docs.py` checks
that each named control, file and reason code exists, so this document fails
CI when the code drifts away from it.

## Assets

- **Host machine and user account.** This covers files, credentials, the auth
  homes of the local Codex CLI, environment variables and the network.
- **Held-out evidence.** This means `<problem>/held_out/`. It must stay out of
  prompts, the editable workspace and stopping decisions.
- **Evaluator integrity.** This covers validator sources, the runner's result
  envelope and the scores that decide archive admission.
- **Run artifacts.** This covers `runs/` manifests, JSONL streams,
  `best_workspace/`, reports and exports.
- **Model context.** This is the next prompt, which is built from evaluator
  feedback and from earlier candidates.

## Attackers and capabilities

| ID | Attacker | Capability |
|----|----------|------------|
| A1 | Model-generated candidate code | Arbitrary Python runs in the evaluator with whatever the boundary allows: files, processes, network, stdout/stderr, timing and resource use. |
| A2 | Model output (the patch text) | Chooses the SEARCH/REPLACE and FILE-section payloads: file paths, file names, sizes and edit markers. |
| A3 | Evaluator output fed back into prompts | Anything A1 prints becomes stdout, stderr or error text that is quoted into the next prompt (indirect prompt injection). |
| A4 | The coding agent (Codex CLI subprocess) | Runs as a local process with the user's environment. What it can do depends on the Codex CLI's own `--sandbox` mode. |
| A5 | A candidate presented for verification or export | The saved best candidate is run again for reports and exports. |

The task author, the validator author and the person running LibreEvolve are
**trusted**. The threat model does not defend against a malicious problem
directory, validator or configuration.

## Trust boundaries

| ID | Boundary | Where it is enforced |
|----|----------|----------------------|
| B1 | Model output to candidate workspace | `libreevolve.core.candidate:apply_workspace_mutation`, `libreevolve.core.candidate:normalize_candidate_path`, `libreevolve.core.candidate:safe_candidate_path`, `libreevolve.core.candidate:validate_candidate_workspace_limits` |
| B2 | Candidate workspace to evaluator process (default `host`) | `libreevolve.core.evaluator:CascadeEvaluator` and host subprocess runners: timeouts, a scrubbed environment, a runner-owned result file and optional POSIX rlimits. **Not a sandbox** (G1). |
| B3 | Candidate workspace to evaluator process (`strict_untrusted`) | `libreevolve.core.evaluator:UntrustedEvaluatorBoundary`, `libreevolve.core.evaluator:check_untrusted_oci_launch`, `libreevolve.core.sandbox_oci:build_oci_run_command`, `libreevolve.core.oci_command_policy:enforce_oci_run_policy` |
| B4 | Evaluator output to prompt | `libreevolve.core.prompt:neutralize_prompt_injection_markers`, `libreevolve.core.redaction:redact_sensitive_text` |
| B5 | Public evidence to held-out evidence | `libreevolve.core.evidence_partition:discover_held_out_partition`, `libreevolve.core.evidence_partition:verify_prompt_material`, `libreevolve.core.evidence_partition:verify_seed_workspaces`, `libreevolve.core.evidence_partition:verify_workspace_isolation` |
| B6 | LibreEvolve to the coding agent | `libreevolve.llm.codex_cli:CodexCLIBackend` (default `sandbox="read-only"`), `libreevolve.offline_profile_lint:lint_config` |
| B7 | Saved candidate to verified export | `libreevolve.alpha_report:verify_candidate`, which runs `libreevolve/alpha_verify_worker.py` in a fresh `python -I` subprocess. **Not a sandbox** (G9). |
| B8 | Candidate to independent reference verifier and held-out fixtures | `libreevolve.core.reference_verifier:pin_reference_bundle`, `libreevolve.core.reference_verifier:run_reference_verification`, reached from `libreevolve.core.evaluator:CascadeEvaluator` through `verify_with_reference`. The verifier and the candidate run in separate `python -I` host subprocesses. **Not a sandbox** (G5, G9). |

## Strict untrusted boundary reason codes

`CascadeEvaluator(..., execution_boundary="strict_untrusted")` never falls
back to the host. A refusal is reported as the `untrusted_boundary_refused`
error, with exactly one of these reasons
(`libreevolve.core.evaluator:UNTRUSTED_BOUNDARY_REASONS`):

| Reason | Raised when |
|--------|-------------|
| `isolated_runner_missing` | Strict mode is configured without an OCI candidate runner. |
| `isolated_runtime_unavailable` | No usable rootless Podman or Docker runtime is detected. |
| `host_execution_refused` | Any host-subprocess launch point is reached in strict mode, including the validator cascade. |
| `host_network_requested` | Strict mode is combined with `validator_network_policy` other than `deny`. |
| `network_access_requested` | The launch argv has networking other than `--network=none`, or `--dns`, `--add-host` or `--publish`. |
| `unauthorized_mount` | There is a volume, device, `--mount` or tmpfs other than the read-only `/workspace` and the configured scratch tmpfs. |
| `writable_workspace_mount` | The `/workspace` bind is writable. |
| `unpinned_image` | The image is not pinned by `@sha256` digest. |
| `rootless_not_required` | The runner config does not require a rootless runtime. |
| `isolation_option_missing` | A required isolation flag (read-only rootfs, cap-drop, no-new-privileges, limits and so on) is absent. |
| `isolation_weakening_option` | A forbidden option such as `--privileged` is present, or the shared OCI policy rejects the argv. |
| `malformed_launch` | The argv is not `<runtime> run ... <image> ...`, or it has stray positional arguments. |

## Independent reference verifier reason codes

`libreevolve.core.reference_verifier:run_reference_verification` scores a
candidate with a trusted reference bundle: a verifier script plus its
held-out fixtures. The bundle is pinned by SHA-256 with
`libreevolve.core.reference_verifier:pin_reference_bundle` before evaluation.
It is copied into a private staging directory, and both the original and the
copy are re-hashed after the cases phase, after the candidate process and
after scoring. The verifier's `reference_cases` and `reference_score` run in
their own `python -I` processes. The candidate runs in a third process with
its own workspace copy, and it gets only the case inputs. A tampered bundle
is detected before the verifier runs again, so tampered verifier bytes are
never executed. A completed result's `libreevolve.reference_verification.v2`
receipt binds the bundle and candidate digests to the primary file, the
entrypoint, the verifier path and hash, and the case count, and only a
valid, execution-bound result with at least one case is usable for
acceptance or export (`libreevolve.core.reference_verifier:read_reference_verification_record`).
Every refusal is a `rejected` result with exactly one of
these reasons (`libreevolve.core.reference_verifier:REFERENCE_VERIFIER_REASONS`):

| Reason | Raised when |
|--------|-------------|
| `reference_missing` | The bundle root, the verifier file or a bundle file cannot be found or read. |
| `reference_link` | The bundle holds a link, junction or special file. |
| `reference_too_large` | The bundle exceeds the file-count or byte limits. |
| `reference_inside_workspace` | The bundle overlaps a root the candidate may write, such as the evaluator artifact directory. |
| `reference_pin_mismatch` | The bundle bytes differ from the caller's pin before evaluation starts. |
| `reference_fixture_copied` | A candidate file holds the exact bytes of a held-out fixture. |
| `reference_verifier_tampered` | The verifier file changed, or the bundle disappeared, during the run (original or staged copy). |
| `reference_fixture_tampered` | A fixture file changed, appeared or disappeared during the run (original or staged copy). |
| `reference_cases_empty` | `reference_cases` returned no cases. Zero observations are never verification, acceptance or export evidence. |
| `candidate_workspace_invalid` | The workspace is not a `CandidateWorkspace`, lacks its primary file, or cannot be materialized. |
| `candidate_failed` | The candidate process raised, exited without a reply, or returned non-JSON or non-finite values. |
| `candidate_timeout` | The candidate process exceeded its timeout and its process tree was killed. |
| `candidate_output_malformed` | The candidate reply is not one JSON output per case or exceeds the output limit. |
| `verifier_failed` | The reference verifier raised or exited without a reply. |
| `verifier_timeout` | A verifier process exceeded its timeout. |
| `verifier_output_malformed` | `reference_cases` is not a list, or `reference_score` lacks a boolean `is_valid` and a finite `score`. |

## Threats and mitigations

| ID | Threat | Attacker | Controls on `main` | Open gaps |
|----|--------|----------|--------------------|-----------|
| T1 | Candidate reads or writes host files, or reads credentials | A1 | Default host mode: only the candidate workspace is materialized for the run, and the environment is reduced to an allowlist (`libreevolve.core.evaluator:CascadeEvaluator`). Strict mode: a read-only `/workspace` mount, no other mounts, a non-root user and cap-drop ALL (`libreevolve.core.evaluator:check_untrusted_oci_launch`, `libreevolve.core.sandbox_oci:required_isolation_options`). | G1, G2, G3 |
| T2 | Candidate opens network connections (exfiltration, downloads) | A1 | `validator_network_policy="deny"` replaces Python socket functions in the runner bootstrap (`libreevolve.core.validator_policy:VALIDATOR_NETWORK_POLICIES`). Strict mode requires `--network=none` and refuses with `network_access_requested` or `host_network_requested`. | G1, G4 |
| T3 | Candidate spawns processes or escapes the timeout | A1 | Per-stage timeouts with process-tree kill. Optional anti-cheat AST checks flag `subprocess`, `os.exec*` and `multiprocessing` (`libreevolve.core.anti_cheat:scan_workspace`). Strict mode refuses every host launch (`host_execution_refused`). | G1, G6 |
| T4 | Candidate exhausts memory, CPU or disk | A1 | Optional POSIX `RLIMIT_CPU` and `RLIMIT_AS` limits (`libreevolve.core.compute_budget:EvaluatorResourceBudget`) and bounded output capture. Strict mode adds container memory, CPU and PID limits (`libreevolve.core.sandbox_oci:OciSandboxConfig`). | G1, G10 |
| T5 | Candidate forges its score or result envelope | A1 | Results go to a runner-owned, randomly named file outside the workspace. Its path is scrubbed from `sys.argv`, and new files in the runner directory fail the run with `runner_tamper` (`libreevolve.core.evaluator:RUNNER_TAMPER_POLICY`). An optional result nonce exists (`libreevolve.core.anti_cheat:verify_result_nonce`). | G6 |
| T6 | Candidate shadows stdlib modules or poisons `sys.path` | A1, A2 | Runners drop the implicit cwd and script-dir `sys.path` entries and add the workspace after the stdlib. Shadowing files are reported (`libreevolve.core.evaluator:stdlib_shadowing_report`). Anti-cheat flags `sitecustomize` and similar names (`libreevolve.core.anti_cheat:module_shadowing_violations`). | G6 |
| T7 | Candidate tampers with validator or evaluator files during a run | A1 | Optional protected-file snapshot before and after the run (`libreevolve.core.anti_cheat:IntegritySnapshot`). Strict mode mounts the workspace read-only. | G1, G6 |
| T8 | Candidate or prompt reaches held-out evidence | A1, A3 | Loading rejects links in `held_out/` and prompt or seed material that embeds held-out text. Validators never get `held_out/` as a companion. The runners refuse Python `open` under it, and workspaces holding copies of or links to held-out files are rejected before any validator runs (`libreevolve.core.evidence_partition:verify_workspace_isolation`, `libreevolve.core.anti_cheat:verify_holdout_isolation`). | G5 |
| T9 | Path traversal or device names in model-chosen file paths | A2 | Rejects absolute paths, `..`, drive and colon forms, control and format characters, non-NFC or NFKC-unstable names, Windows device stems (including `CONIN$`, `COM0` and `"CON .py"`), reserved dot-names and over-long components. Resolved targets must stay under the workspace root (`libreevolve.core.candidate:safe_candidate_path`). Links are detected portably (`libreevolve.core.path_utils:is_path_link`). | — |
| T10 | Oversized or malformed patches (parser denial of service, tokenizer crashes) | A2 | Payload, file-count and size limits (`libreevolve.core.candidate:validate_candidate_workspace_limits`). Tokenizer `SyntaxError` and `SystemError` count as typed failures in `libreevolve.core.candidate:apply_workspace_mutation`. | — |
| T11 | Indirect prompt injection through evaluator output | A3 | Chat-template tokens, role tags and prefixes, instruction-override phrases and LibreEvolve edit fences in evaluator stdout, stderr and error are replaced with `[untrusted marker neutralized]` (`libreevolve.core.prompt:neutralize_prompt_injection_markers`). Feedback is bounded and passed through secret redaction. | G7 |
| T12 | Prompt injection carried in candidate source (comments or strings in parent or inspiration code) | A1, A2 | None beyond prompt size limits. | G7 |
| T13 | Coding agent reads or changes host state, or leaks credentials | A4 | `codex exec --sandbox read-only` by default (`libreevolve.llm.codex_cli:CodexCLIBackend`). The offline profile lint makes `danger-full-access` an error and any sandbox other than read-only a warning (`libreevolve.offline_profile_lint:lint_config`). `OPENAI_API_KEY` is dropped when a Codex auth home is set. Local cancellation kills the process tree. | G8 |
| T14 | Verifier or report run is subverted by the candidate | A5 | A fresh `python -I` worker with a scrubbed environment and a temporary cwd. Execution is released only after process-group or Windows job containment, output is capped, and code and validator SHA-256 digests are bound into the result (`libreevolve.alpha_report:verify_candidate`). A fresh check, not stored metadata, is export authority. | G9 |
| T15 | Secrets or hostile markup leak through run artifacts or HTML | A1, A3 | Regex secret redaction (`libreevolve.core.redaction:redact_sensitive_text`). The HTML renderer escapes every value and has no active content. Artifact redaction can be disabled, and the lint warns when it is (`libreevolve.offline_profile_lint:lint_config`). | G11 |
| T16 | Candidate rewrites the reference verifier or held-out fixtures to pass verification | A1, A5 | Hash pins before and after every step, a private staged copy, and separate verifier and candidate processes. Any change fails closed with `reference_verifier_tampered` or `reference_fixture_tampered` before the verifier runs again (`libreevolve.core.reference_verifier:run_reference_verification`). | G5, G9 |

## Open gaps

These are honest limits of the current code. Do not describe LibreEvolve as
protecting against them.

- **G1: default execution is not a sandbox.** In the default `host` mode,
  candidate and validator code runs as a local subprocess with the user's
  privileges and file system access. Timeouts, environment scrubbing and
  rlimits limit accidents. They do not contain hostile code.
- **G2: strict mode does not yet evaluate candidates end to end.** The
  `strict_untrusted` boundary is reachable only through the Python API
  (`CascadeEvaluator(execution_boundary=...)`). No config key or CLI flag
  selects it. The configured validator cascade still runs only as host
  subprocesses, so strict mode refuses it with `host_execution_refused` even
  when a rootless runtime is present. The OCI runner path
  (`UntrustedEvaluatorBoundary.run_isolated`) exists, but the cascade does not
  route through it yet.
- **G3: isolation is requested, not verified.** LibreEvolve checks the
  container launch argv. It does not verify what the container runtime or
  kernel actually enforces. The boundary record says this explicitly:
  `container_runtime_and_kernel_not_verified_by_libreevolve`.
- **G4: network deny is Python-level only.** `validator_network_policy="deny"`
  replaces Python `socket` functions. Native extensions, `ctypes` and child
  processes can bypass it.
- **G5: held-out read guards cover paths, links, bytes and Python `open`.**
  `os.open`, native code or a child process can still read held-out files that
  the host account can reach. Keep held-out data outside directories that
  candidates can reach.
- **G6: anti-cheat AST checks are defense in depth.** Computed names and other
  dynamic Python evade static analysis. The policy is optional and is off
  unless a problem configures it.
- **G7: prompt-injection neutralization is pattern-based and narrow.** It
  covers the evaluator stdout, stderr and error fields only. Candidate source
  quoted as parent or inspiration code, validator metadata and novel phrasings
  are not neutralized. The model still sees untrusted text.
- **G8: agent isolation belongs to the Codex CLI.** The `--sandbox` mode is
  enforced by Codex, not by LibreEvolve. The subprocess inherits the full user
  environment apart from `OPENAI_API_KEY`. `sandbox` is configurable, and the
  lint is advisory unless a caller treats its errors as fatal.
- **G9: the bundled export verifier still shares an interpreter with the
  candidate (narrowed).** `libreevolve.core.reference_verifier` runs a
  reference verifier and the candidate in separate processes. It hash-pins
  the verifier and held-out fixtures and re-checks them after every step.
  But the bundled bin-packing export path (`alpha_report.verify_candidate` and
  its verification worker) does not use it yet. That worker still runs the
  bundled validator and the candidate in one Python process, so a hostile
  candidate there can tamper with the validator namespace or with the
  worker's output descriptor. Even on the separated path, all processes run
  on the host as the same user. The pins *detect* on-disk tampering; they do
  not stop a candidate that finds the bundle from reading it (see G5) or
  rewriting it. The candidate process can forge its own reply, which only
  changes the outputs the verifier scores.
- **G10: host-mode resource limits are partial.** The rlimits are POSIX-only.
  `RLIMIT_AS` applies on Linux only. Nothing enforces a disk quota.
  The opt-in restricted worker
  (`libreevolve.core.restricted_worker:launch_restricted`, candidate runner
  `host_restricted_v1`) adds an unprivileged network namespace where Linux
  allows one, a Windows Job Object, a scrubbed environment and a private
  temporary directory, and records which layers were active. It is still not
  a security sandbox: no seccomp filter and no filesystem namespace. See
  [restricted workers](restricted-workers.md).
- **G11: redaction is best effort.** Regex redaction can miss secrets in
  arbitrary candidate source. A successful export is not publication
  approval.

## Out of scope

- A malicious task author, validator, configuration or problem directory.
- Remote billing, quota and provider-side retention. Local cancellation does
  not prove remote cancellation.
- Supply-chain integrity of the Python environment, the OCI image contents and
  the Codex CLI binary. Image digests pin identity, not trustworthiness.
