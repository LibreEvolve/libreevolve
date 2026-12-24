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
- [Prompt budgets and mutations](prompt-budgets.md): section drop order,
  protected notices, failure-memory redaction and prompt-mutation parsing.
- [Multi-objective scoring](multi-objective-scoring.md): metrics.yaml
  constraints and weighted, Chebyshev or lexicographic fitness aggregation.
- [Candidate build inputs](language-build-metadata.md): language, toolchain
  and `toolchain.lock` validation and verification; not a build runner.
- [Local Ollama route](operations/local-ollama-route.md): configuring an
  explicit loopback Ollama backend; offline-tested only, no live evidence.

## Research

- [EvoTrace source dossier](research/2605-20086/notes.md): trace methods, reported findings and limitations.
- [DeltaEvolve source dossier](research/2602.02919/README.md): method, reported evaluation and reproduction boundaries.
- [Intentmaking and sensemaking](research/2605.05921/README.md): public-source
  study findings, limitations and possible implications.
- [Ramsey numbers paper dossier](research/2603.09172/README.md): public-source method, evidence and reproduction gaps.
- [Optional model-update contract](model-update-contract.md): pre-implementation
  declaration validator for a ThetaEvolve-style adapter; no training or live evaluation.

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
