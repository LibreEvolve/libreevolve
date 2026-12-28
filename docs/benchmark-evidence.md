# Benchmark evidence: contracts, hardening and certification

Engineering preview. These modules are library entry points; there is no CLI
command for them yet. They make no model or network request.

| Module | Record | What it checks |
|---|---|---|
| `matrix_artifact_identity` | `libreevolve.matrix_artifact_inventory.v1` | Inventories explicitly named local regular files with bounded reads and rechecks their bytes; names are limited to 4096 characters and 64 components. Requires descriptor-relative no-follow access and fails closed where unavailable. It does not discover or publish artifacts. |
| `benchmark_run_contract` | `libreevolve.benchmark_run_contract.v1`, `libreevolve.benchmark_run_record.v1` | A run declares its bundled benchmark, evidence tier, pinned seeds (with a minimum count), score precision, verifier-bundle digest, input pins, held-out fingerprints and expected artifacts. The run record must cover every pinned seed exactly once. Its artifacts are re-hashed from disk. |
| `benchmark_hardening` | `libreevolve.benchmark_hardening_report.v1` | Re-pins the reference verifier and the inputs. Checks the run against its contract. Scans every artifact for held-out case fingerprints. Requires an independent replay to reproduce each seed's candidate digest, receipt digest and quantized score. A check that did not run is reported as `not_run`, never as `passed`. |
| `result_certification` | `libreevolve.result_claim.v1` → `libreevolve.result_certification.v1` | Re-checks a claim from its hashed artifacts. A matrix decomposition is re-certified exactly with `matrix_certification`. A benchmark candidate is re-scored by a freshly pinned reference verifier, through `cli_benchmarks.verify_benchmark`. A tensor-rank witness is re-checked with `tensor_rank_witness`, and a Heilbronn, spherical-code or polygon construction with `combinatorial_geometry`; geometry values are exact rationals, quantized for the claim. The stored certificate is never trusted. Every refusal has a typed reason. |
| `math_outcomes` | `libreevolve.math_outcome.v1`, `libreevolve.math_outcome_summary.v1` | Records one instance's quantized value, its direction and its prior best. The comparison is recomputed with decimals. Summaries are kept per evidence tier. |
| `systems_results` | `libreevolve.systems_result.v1` | Holds the domain gates (`optimization`, `heldout`, `reference_correctness`) and the per-domain readiness rules. A passed gate must cite an artifact, and readiness re-hashes it. |
| `benchmark_goal_prompt` | `libreevolve.benchmark_goal_prompt.v1` | Pins the task text a run gives the model: its SHA-256, character count and limit, the target lane, a `no_secrets` redaction policy and a "not evidence" boundary. Refuses secret-like text, using main's credential scanner and redaction rules, and refuses held-out cases found in the prompt. |
| `benchmark_provider_profile` | `libreevolve.benchmark_provider_profile.v1`, `libreevolve.benchmark_run_declaration.v1` | Describes the intended live lane and budget. The backend must pass main's `Config.validate`, so Codex is limited to the preview `gpt-5.6-luna`/`high` lane, with local auth and no CI. The profile stays `not_certified` and never claim-ready. `validate_run_declaration` binds a contract, a profile and a prompt by digest, and requires a `live_model` contract. |
| `appendix_b_registry` | `libreevolve.appendix_b_target_registry.v1` (`alphaevolve_appendix_b.json`), `libreevolve.appendix_b_row_comparison.v1` | The 13 Appendix B families as target rows: direction, plus the prior and reported values as decimal strings at the paper's stated precision. All rows are labelled `paper_reported_not_reproduced`. A row links to a verifier or bundled benchmark only where main has one. `compare_outcome_to_row` labels a comparison `verified_<tier>` only after re-checking the outcome's proof. |

## Matrix artifact inventory under concurrent changes

Inventory creation and rechecking open each component of the root directory
path without following symbolic links. A trailing slash or `/.` leaves this
check in effect.

After hashing all selected files, inventory creation and rechecking walk each
path again from the same open root without following links. The root and selected
files stay open throughout. The initial walk reuses up to 63 open directories
across files and closes any additional directories after each path. Each
directory below the root must retain its device, inode and change time.
An unrelated change in one of these directories can therefore cause a refusal.
Each file must match its original open descriptor, size, modification time
and change time.

These checks run in sequence. A component can change after its last check,
even before the function returns. The root stays pinned to the directory
opened at the start. Callers that need a consistent snapshot should use an
immutable tree or prevent concurrent changes through subsequent use.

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

## Portable matrix witness bundles

`libreevolve.tools.witness_export.export_witness(witness, claim, destination)`
accepts a supplied tensor witness record and a claim with `field`,
`expected_shape` (`[n, m, p]`), and `claimed_rank`. It rechecks the exact
identity and requires the claim to match before creating a new destination.
The output contains canonical `witness.json`, a standard-library-only
`verify.py`, and `SHA256SUMS` for those two files. Before execution, check the digest of `verify.py` against a trusted digest
obtained independently of the bundle. Run `python -I /path/to/bundle/verify.py`
from any directory to recheck the bundle. The result is a rank upper bound,
not a proof of optimality. Hashes help detect changes when compared with a
trusted copy; they do not establish authorship. No executable candidate is
interpreted as a witness. Saved-run discovery and a CLI are not yet available.

For nonintegral Python `Fraction` coefficients, the bundle uses a rational
string when both parts fit in 64 decimal digits. Larger fractions use
`{"$fraction":[numerator,denominator]}` with two integers and a positive
denominator, including inside complex pairs. Each JSON integer must fit
the isolated Python 3.12 limit of 4,300 decimal digits and any stricter
limit set in the exporting process.
