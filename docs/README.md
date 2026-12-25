# LibreEvolve documentation

LibreEvolve is an engineering preview for bounded Python bin-packing
optimization with Codex OAuth. Read the [quickstart](alpha-quickstart.md)
before requesting subscription-backed work; it is the single maintained source
for clone, install, offline, seed-only and live commands.

## Start and understand

- [Engineering-preview quickstart](alpha-quickstart.md): support matrix,
  installation, offline preflight, seed-only inspection, optional live route,
  collision behavior and source selection.
- [Reading saved results](results.md): status, validity, quality, retention,
  held-out checks, usage and no-result outcomes.
- [Safety and scope](safety.md): host-access execution, credentials, local
  artifacts, holdout boundaries and subscription-use limits.
- [Saved artifact contract](run-artifacts.md): persisted files, provenance,
  incomplete state and fail-closed behavior.
- [Evaluation cascade](evaluation-cascade.md): stage order, promotion rules
  and stable exit-reason categories.
- [Benchmark evidence](benchmark-evidence.md): run contracts, hardening
  checks, independent result certification and evidence-tiered outcomes.
- [Prompt budgets and mutations](prompt-budgets.md): section drop order,
  protected notices, failure-memory redaction and prompt-mutation parsing.
- [Multi-objective scoring](multi-objective-scoring.md): metrics.yaml
  constraints and weighted, Chebyshev or lexicographic fitness aggregation.
- [Candidate build inputs](language-build-metadata.md): language, toolchain
  and `toolchain.lock` validation and verification; not a build runner.
- [Local Ollama route](operations/local-ollama-route.md): configuring an
  explicit loopback Ollama backend; offline-tested only, no live evidence.

## Architecture and configuration

These guides describe what `main` does today and label modules that exist but
are not yet wired into a run.

- [Architecture](architecture.md): the evolve loop, module map and
  built-but-unwired components.
- [Configuration](configuration.md): every `Config` field and default,
  `config.yaml` rules and CLI flag mapping.
- [LLM backends](backends.md): built-in backend types, credentials,
  selection, retries and preview rules.
- [Plugins](plugins.md): hook contract, built-in plugins and entry-point
  plugins.
- [Problem format](problem-format.md): problem directory layout, `metrics.yaml`,
  the `evaluate` contract, seeds and held-out evidence.
- [CLI run, resume and export](cli-run-resume-export.md): run flags,
  checkpoint resume and verified export.
- [Archive event replay](archive-event-replay.md): read-only archive-state
  verification from saved events.
- [Run artifact completeness](run-artifact-completeness.md): the manifest's
  artifact bundle report and its limits.
- [External command policy](external-command-policy.md): host-command
  allowlists for `candidate_runner` stages.
- [Compute budget](compute-budget.md) and
  [compute-budget configuration](compute-budget-config.md): accounting
  primitives and config block, not yet wired into runs.

## Research

- [EvoTrace source dossier](research/2605-20086/notes.md): trace methods, reported findings and limitations.
- [DeltaEvolve source dossier](research/2602.02919/README.md): method, reported evaluation and reproduction boundaries.
- [Intentmaking and sensemaking](research/2605.05921/README.md): public-source
  study findings, limitations and possible implications.
- [Ramsey numbers paper dossier](research/2603.09172/README.md): public-source method, evidence and reproduction gaps.
- [Optional model-update contract](model-update-contract.md): pre-implementation
  declaration validator for a ThetaEvolve-style adapter; no training or live evaluation.

## Legacy and inert modules

Some engineering-preview modules validate fictional, caller-supplied data.
They execute no candidate, evaluator or model call, and their results are not
evidence that anything ran.

| Module | Status | What it does | Real executable replacement |
|---|---|---|---|
| `libreevolve.fictional_batch` | Deprecated; warns on import | Groups caller-supplied fictional records | Frozen candidate and history records ([cross-tier contracts](adr/alphaevolve_data_contracts.md)) and the archive events `libreevolve.core.database` writes |
| `libreevolve.fictional_outcomes` | Deprecated; warns on import | Maps caller-supplied flags to an outcome label | `libreevolve.core.evaluator` results and `libreevolve.core.reference_verifier` receipts |
| `libreevolve.stage_receipts` | Legacy; imports `fictional_outcomes` | Checks the order of fictional precomputed stage receipts | The evaluator's `configured_stage_results` ([evaluation cascade](evaluation-cascade.md)) |

The deprecated modules remain importable for backward compatibility, and their
schema tests still run. `tests/test_no_inert_runtime_stubs.py` checks two
things. First, it builds a static AST import graph and imports the modules in
a fresh interpreter to show that the loop, database, evaluator, CLI and every
module under `core`, `llm` and `population` load no `fictional_*` module,
directly or transitively. Second, it fails any module under `core`, `llm`,
`population` or `problems/benchmarks` that has no non-trivial function or
method, meaning it holds only constants, plain dataclasses or empty stubs.
The exception is a module on its reviewed pure-schema allowlist, which today
holds `core/loop_models.py` and `llm/base.py`. The checks cover the
structure of imports and code only. They do not show that any module is
correct.

## Work on the project

- [Contributing](contributing.md): focused changes, offline checks and review
  expectations.
- [Development checks](development.md): the retained test suite and package
  build/provenance checks.
- [Roadmap](roadmap.md): what is available today and what remains future work.
- [Release checklist](release-checklist.md): source, distribution and
  publication gates.

The public source repository is
[LibreEvolve/libreevolve](https://github.com/LibreEvolve/libreevolve). The
documentation describes source and local artifacts only. Hosted CI now covers
the retained offline suite and installed-wheel workflow for the candidate
commit; this does not claim a published package, deployed website, fresh live
run or external usability.
