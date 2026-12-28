# Benchmark evidence: contracts, hardening and certification

Engineering preview. These modules are library entry points; there is no CLI
command for them yet. They make no model or network request.

| Module | Record | What it checks |
|---|---|---|
| `benchmark_run_contract` | `libreevolve.benchmark_run_contract.v1`, `libreevolve.benchmark_run_record.v1` | A run declares its bundled benchmark, evidence tier, pinned seeds (with a minimum count), score precision, verifier-bundle digest, input pins, held-out fingerprints and expected artifacts. The run record must cover every pinned seed exactly once. Its artifacts are re-hashed from disk. |
| `benchmark_hardening` | `libreevolve.benchmark_hardening_report.v1` | Re-pins the reference verifier and the inputs. Checks the run against its contract. Scans every artifact for held-out case fingerprints. Requires an independent replay to reproduce each seed's candidate digest, receipt digest and quantized score. A check that did not run is reported as `not_run`, never as `passed`. |
| `result_certification` | `libreevolve.result_claim.v1` → `libreevolve.result_certification.v1` | Re-checks a claim from its hashed artifacts. A matrix decomposition is re-certified exactly with `matrix_certification`. A benchmark candidate is re-scored by a freshly pinned reference verifier, through `cli_benchmarks.verify_benchmark`. A tensor-rank witness is re-checked with `tensor_rank_witness`, and a Heilbronn, spherical-code or polygon construction with `combinatorial_geometry`; geometry values are exact rationals, quantized for the claim. The stored certificate is never trusted. Every refusal has a typed reason. |
| `claim_matrix` | `libreevolve.claim_matrix.row.v1` | Compares a cited source with a freshly certified local matrix-rank result and paired, same-budget run records. Refuses unsupported tasks, mismatched identities, metrics, budgets and scores. |
| `math_outcomes` | `libreevolve.math_outcome.v1`, `libreevolve.math_outcome_summary.v1` | Records one instance's quantized value, its direction and its prior best. The comparison is recomputed with decimals. Summaries are kept per evidence tier. |
| `systems_results` | `libreevolve.systems_result.v1` | Holds the domain gates (`optimization`, `heldout`, `reference_correctness`) and the per-domain readiness rules. A passed gate must cite an artifact, and readiness re-hashes it. |
| `benchmark_goal_prompt` | `libreevolve.benchmark_goal_prompt.v1` | Pins the task text a run gives the model: its SHA-256, character count and limit, the target lane, a `no_secrets` redaction policy and a "not evidence" boundary. Refuses secret-like text, using main's credential scanner and redaction rules, and refuses held-out cases found in the prompt. |
| `benchmark_provider_profile` | `libreevolve.benchmark_provider_profile.v1`, `libreevolve.benchmark_run_declaration.v1` | Describes the intended live lane and budget. The backend must pass main's `Config.validate`, so Codex is limited to the preview `gpt-5.6-luna`/`high` lane, with local auth and no CI. The profile stays `not_certified` and never claim-ready. `validate_run_declaration` binds a contract, a profile and a prompt by digest, and requires a `live_model` contract. |
| `appendix_b_registry` | `libreevolve.appendix_b_target_registry.v1` (`alphaevolve_appendix_b.json`), `libreevolve.appendix_b_row_comparison.v1` | The 13 Appendix B families as target rows: direction, plus the prior and reported values as decimal strings at the paper's stated precision. All rows are labelled `paper_reported_not_reproduced`. A row links to a verifier or bundled benchmark only where main has one. `compare_outcome_to_row` labels a comparison `verified_<tier>` only after re-checking the outcome's proof. |

## Evidence tiers and verification

Every record carries one evidence tier:

- `fixture`: hand-authored and checked in.
- `synthetic`: produced offline by deterministic code.
- `live_model`: produced by a real model run.

An outcome starts as `claimed`. Only `verify_math_outcome` or
`verify_systems_result` can turn it into `verified`. Each needs a passing
certification for the same claim (bound by digest), at the same tier and for
the same value.

A `live_model` outcome also needs the run's `manifest.json` and
`llm_calls.jsonl`, cited by path and SHA-256. Both files are re-hashed, and
the declared number of `libreevolve.llm_call.v1` rows must be present. A
fixture or synthetic record cannot carry live provenance. A record that is
only relabelled is rejected by `is_live_verified`.

## Determinism

Raw floats are never hashed or compared exactly. A value is quantized to a
declared number of decimals (rounded half-even) and stored as a decimal
string. Reports serialise with sorted keys, so identical inputs give
byte-identical JSON.

## Boundaries

- Verifiers and candidates run as local subprocesses. That is not a security
  sandbox.
- A certification means a fresh local re-check agreed with the claim. It is
  not external reproduction.
- The live-provenance check proves that the cited files exist, are unchanged
  and are shaped like a live run's artifacts. It cannot prove that a remote
  provider served the calls.
- Held-out leakage is detected only in recorded artifacts.

The tests use fictional "live" files only to exercise these checks. They are
not live evidence.

## Source versus local rows

`build_claim_row` accepts a source mapping with `version`, `locator`, `task`,
`objective`, `direction`, decimal-string `value` and `comparison`. It currently
supports `exact` comparisons of matrix multiplication `rank` (minimize), with
task identifiers such as `matrix:2x2x2`. The claim must include
`local_run_digest`, the canonical record digest of the local treatment run.
That run's score and evaluator task must agree with the freshly certified
claim; both arms must pass the fairness audit. Sorted refusal codes explain
blocked rows. Source details and local observations remain separate.

A reproduced row describes agreement among the supplied records and the
fresh local witness check. The caller supplies the citation, run records and
the claim's link to the run; the reducer cannot establish their provenance or
prove that the run produced the witness. Other task kinds and comparison rules
remain unsupported. This reducer neither executes benchmarks nor approves a
release.
