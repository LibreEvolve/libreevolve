# Benchmark evidence: contracts, hardening and certification

Engineering preview. These modules are library entry points; there is no CLI
command for them yet. They make no model or network request.

| Module | Record | What it checks |
|---|---|---|
| `benchmark_run_contract` | `libreevolve.benchmark_run_contract.v1`, `libreevolve.benchmark_run_record.v1` | A run declares its bundled benchmark, evidence tier, pinned seeds (with a minimum count), score precision, verifier-bundle digest, input pins, held-out fingerprints and expected artifacts. The run record must cover every pinned seed exactly once. Its artifacts are re-hashed from disk. |
| `benchmark_hardening` | `libreevolve.benchmark_hardening_report.v1` | Re-pins the reference verifier and the inputs. Checks the run against its contract. Scans every artifact for held-out case fingerprints. Requires an independent replay to reproduce each seed's candidate digest, receipt digest and quantized score. A check that did not run is reported as `not_run`, never as `passed`. |
| `result_certification` | `libreevolve.result_claim.v1` → `libreevolve.result_certification.v1` | Re-checks a claim from its hashed artifacts. A matrix decomposition is re-certified exactly with `matrix_certification`. A benchmark candidate is re-scored by a freshly pinned reference verifier, through `cli_benchmarks.verify_benchmark`. The stored certificate is never trusted. Every refusal has a typed reason. |
| `math_outcomes` | `libreevolve.math_outcome.v1`, `libreevolve.math_outcome_summary.v1` | Records one instance's quantized value, its direction and its prior best. The comparison is recomputed with decimals. Summaries are kept per evidence tier. |
| `systems_results` | `libreevolve.systems_result.v1` | Holds the domain gates (`optimization`, `heldout`, `reference_correctness`) and the per-domain readiness rules. A passed gate must cite an artifact, and readiness re-hashes it. |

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
