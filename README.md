<!-- showcase:banner:start -->
<p align="center">
  <img src="docs/images/banner.png" alt="libreevolve by LibreEvolve" width="100%">
</p>
<!-- showcase:banner:end -->

<!-- showcase:nav:start -->
**LibreEvolve** · [All repositories](https://github.com/LibreEvolve) · [Docs](docs/README.md) · [Contributing](https://github.com/LibreEvolve/.github/blob/main/CONTRIBUTING.md) · [Security](https://github.com/LibreEvolve/.github/blob/main/SECURITY.md)
<!-- showcase:nav:end -->

![Icon of an open-top deep emerald bin packed with rectangular blocks and a golden square at its center, on a flat pale background](assets/intro.svg)

# LibreEvolve

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-mark.svg">
  <img src="assets/logo-mark-light.svg" alt="LibreEvolve" width="80" height="80">
</picture>

**Evolve code. Show the evidence.**

## About

LibreEvolve is an **open-source workbench for inspectable code-evolution experiments**. **Engineering preview: bounded Python bin-packing optimization with Codex OAuth.**

The preview starts from a deliberately simple Python bin-packing heuristic and searches a bounded local space of changes. It saves candidate workspaces, evaluations, archive events, and model-call records in a run directory, so you can read the evidence yourself. Reports and exports check the selected candidate again in fresh local subprocesses before you rely on it.

The product is an experiment you can examine, not a promise that every search improves code. No improvement is a valid result. A successful named check is not proof of universal correctness, optimality, security, or performance.

### What makes it worth inspecting

| | |
| --- | --- |
| **Bounded by design** | Local call, evaluation and runtime limits keep a run small enough to follow. They are not token or dollar caps, and subscription usage may stay unknown. |
| **Saved, not summarized** | Candidate workspaces, evaluations, archive events and LLM calls land in a run directory you can read. |
| **Honest by construction** | Run status, validity, quality, retention and usage stay separate, so a finished run is never mistaken for a win. |
| **Checked again before use** | Reports and exports re-run the selected candidate in fresh local subprocesses instead of trusting old metadata. |

### What is available today

- A source install for the public engineering-preview checkout.
- Local initialization and an offline task/evaluator preflight that makes no provider request.
- One documented model lane: Codex OAuth with `gpt-5.6-luna` and high reasoning. A local login does not prove account-specific model access.
- Bounded runs whose saved artifacts can be inspected with their status, validity, quality, retention and usage kept distinct.
- A local HTML report and an export that freshly checks the selected candidate on named training and held-out cases.

An approved inspectable example viewer is not included in this branch. The seed-only flow in the quickstart is an onboarding check, not an optimization result or live-model demonstration.

Other built-in providers (openai, anthropic, gemini and ollama) exist in code and are tested offline with fake SDKs only. They have no live evidence and are not part of the documented lane. Other plugins, other benchmarks and experimental tools are not capabilities of this public engineering preview until they land in this repository with offline tests. Public, source-based [research dossiers](docs/README.md#research) are documentation; they do not imply an implementation or scientific reproduction.

### Where the project is going

LibreEvolve is being expanded toward an open-source implementation of the architecture described in the AlphaEvolve paper ([arXiv:2506.13131](docs/research/2506.13131/source.md)). The direction is organized into ten epics. The table separates what is **available today** on `main` from **planned architecture** that is not yet a capability; the [roadmap](docs/roadmap.md) holds the details.

| Epic | Available today | Planned architecture (not yet available) |
| --- | --- | --- |
| Core Loop & Async Distributed | Serial, bounded propose–evaluate–admit loop with local call/runtime limits, cancellation and run-local seeded randomness. | Asynchronous pipeline and distributed controller/worker evaluation. |
| LLM Ensemble | Ensemble scheduler (UCB1 or throughput/depth) and call ledger; the documented lane is Codex OAuth. Offline envelope contracts exist for other response formats but are not provider adapters. | Additional provider adapters and fast/strong model mixes. |
| Mutation Engines | SEARCH/REPLACE diff and full-rewrite modes over `EVOLVE-BLOCK` regions. | Further edit strategies and adaptive selection between them. |
| Prompt Evolution | Prompt sampler plus a local prompt database that selects prompt variants and records rewards. | Model-written meta-prompt evolution. |
| Population/QD | Island model with migration and MAP-Elites retention behind one program database. | Richer descriptors and multi-objective archives. |
| Evaluation & Sandboxing | Staged local evaluator cascade; fresh-subprocess verification on named training and held-out cases. This is not a security sandbox. | Container or VM isolation as an option, never assumed. |
| Math & Systems Benchmarks | One bundled Python bin-packing task in the documented preview. | Mathematical and systems tasks with honest evaluators. |
| Multi-Language Runners | Python seed programs and Python validators. | Runners for other languages. |
| Optional Plugins/ThetaEvolve | Python-only [synthetic hint diagnostics](docs/plugins.md#internal-synthetic-diagnostics). | Optional, separately installed plugins, including ThetaEvolve-style extensions. |
| Observability & Provenance | Run artifacts, archive and LLM-call logs, git/runtime provenance, HTML report, verified export, and sanitized share export. | Dashboards, lineage views, and cross-run comparison. |

Planned items carry no schedule, benchmark claim or live-model evidence. Offline tests never stand in for a live run.

## Install

Install from a source checkout. The repository does not advertise a package-registry install. Section 1 of the [canonical quickstart](docs/alpha-quickstart.md) gives the clone and install steps for Linux, WSL and Windows PowerShell, including the editable install with the `dev` extra and `pip check`.

### Support boundary

The package metadata declares Python `>=3.11`, which is a compatibility floor rather than a complete validation matrix. The documented reference route uses Python 3.12 on Linux or WSL. Windows installation and the offline preflight are documented with Python 3.12 in PowerShell, but native Windows Codex execution and external usability remain unvalidated. Other Python and operating-system combinations are not the documented reference route. The support matrix in the quickstart gives the evidence boundary.

On Windows, use `.venv\Scripts\python.exe` and `.venv\Scripts\libreevolve.exe` in place of the `.venv/bin/` paths in the quickstart.

## Quick Start

The quickstart begins with an offline check that makes no provider request. Create a new task directory, run the offline preflight, run a seed-only pass that evaluates the seed and makes no model request, then inspect, report and export the saved run. The exact command for each step is in the canonical quickstart.

### Start with the canonical quickstart

The complete clone, install, offline, seed-only and live authorization path is maintained in [the engineering-preview quickstart](docs/alpha-quickstart.md). It is the command source for the other docs. Use a fresh destination whenever the CLI says an output already exists.

Before you authorize subscription use, read [safety and scope](docs/safety.md) and [how to read a result](docs/results.md). Candidate execution has host access and is not a security sandbox. Local call and runtime bounds are not dollar or hard-token limits; subscription charges and quota may remain unknown.

## Usage

### How a run moves

1. **Seed.** Initialize the bundled bin-packing task and inspect its intentionally simple heuristic.
2. **Change.** Propose and evaluate bounded local changes, optionally through the Codex OAuth lane after you authorize your own subscription use.
3. **Inspect.** Read the saved run. Completion, validity, training quality, retention and recorded usage are separate dimensions, so a finished run is not the same as a retained win.
4. **Verify.** Freeze your selection, then let a fresh export check it on named training and held-out cases and record its identity.

### Live Codex route

The initialized configuration uses the Codex OAuth lane with `gpt-5.6-luna` and high reasoning. A local login does not prove account-specific model access. The live route requires a Codex CLI on `PATH` and an authorized ChatGPT/OAuth login; API-key authentication is not this lane. Review [safety and scope](docs/safety.md) and the task's `config.yaml` before a live request. The live commands are in section 4 of the quickstart.

The initialized defaults allow three CLI calls, four evaluations, 900 seconds per run, 180 seconds per CLI call, 10-second evaluator timeouts, and no retry or fallback. These are local work bounds, not hard token or dollar limits. Subscription charges, quota and in-flight usage may remain unknown. The documentation describes the route; it does not claim that a live request succeeds.

### Outputs and source selection

The CLI fails closed when an output already exists. A new task directory, a new `runs/NAME` directory for `--run-name`, a new non-symlink `.html` file for `alpha report --output`, and a new directory for `alpha export` are each required. The run command replaces existing artifacts only with `--overwrite`.

Export normally selects the saved candidate and checks a matching `best_workspace/` copy. If workspace bytes differ from saved history, export requires an explicit source choice:

```bash
.venv/bin/libreevolve alpha export RUN DESTINATION --source workspace
.venv/bin/libreevolve alpha export RUN DESTINATION --source history
```

`alpha report` always checks the on-disk workspace when that artifact is available. It surfaces missing, corrupt or mismatched state and never selects history. Only `alpha export` takes `--source`. Export records the selected source and its identity; the report records the workspace it checked. See [saved artifacts](docs/run-artifacts.md) and [reading results](docs/results.md) for the artifact contract and result interpretation.

### Cancellation

Press Ctrl+C during a run to cancel. The CLI exits with code 130 and attempts to preserve an aborted manifest and best-so-far artifacts. Local process cleanup does not prove remote provider cancellation or that subscription usage stopped. Forced termination or persistence failure can leave incomplete artifacts; inspection and export fail closed when required state is absent.

### Candidate and evaluator boundary

The candidate implements `pack(items, capacity)` in `packing-task/initial_programs/seed.py`. A problem can pin seed content with [seed digests](docs/seed-digests.md). Training and held-out cases are separate; held-out results must not drive prompts, selection, tuning, or stopping. Quality is a bin-packing measure for a named corpus, not accuracy or speed.

Candidate and validator Python execute in timed local subprocesses with host access. This is not a security sandbox. Use trusted tasks and an appropriately isolated development environment. Review [safety and scope](docs/safety.md) before sharing source, logs, or HTML.

## Configuration

The CLI reads `config.yaml` from the task directory. It accepts only known configuration fields, rejects duplicate or unknown keys, and rejects literal credentials. The effective configuration is built in this order: the `Config` defaults, the task's `config.yaml`, an optional `--config PROFILE`, the `--backend` or `--backends` flags, and explicit CLI flags. A key set in a later layer replaces the earlier value whole; lists are never merged.

The preview requires local evaluation, runtime and model-call bounds. Token and dollar caps are refused, because subscription charges are unknown. A `codex` backend must use `gpt-5.6-luna` with `reasoning_effort: high`. An `ollama` backend must use a loopback host.

Use environment-variable references for credentials. Keys never go in config. The CLI reads credentials only from the variables a backend names, plus the documented provider defaults: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` or `GOOGLE_API_KEY`, `OPENAI_BASE_URL` and `OLLAMA_HOST`. Codex home overrides are described in the [backend documentation](docs/backends.md). CLI error messages are redacted.

See [configuration](docs/configuration.md) for every field and default, the `config.yaml` rules and the CLI flag mapping. That page also notes that `compute_budget` is normalized but not yet used by a run.

## Development

Use the [development guide](docs/development.md) for prerequisites, focused offline checks, distribution checks and repository boundaries. From the repository root, the documented checks are:

```bash
.venv/bin/python -m pytest tests/ --tb=short
.venv/bin/python -m build --wheel --sdist
```

The offline suite uses local fixtures, fake provider doubles and seed-only evaluation. It does not establish live-model behavior, deployment or external usability.

### Read, contribute and release

- [Documentation index](docs/README.md)
- [Quickstart and command reference](docs/alpha-quickstart.md)
- [Reading saved results](docs/results.md)
- [Safety and scope](docs/safety.md)
- [Saved artifact contract](docs/run-artifacts.md)
- [Contributing](docs/contributing.md)
- [Development checks](docs/development.md)
- [Roadmap and present/future boundary](docs/roadmap.md)
- [Release checklist](docs/release-checklist.md)

Contributions should preserve the engineering-preview scope, keep training and held-out evaluation separate, and include focused offline tests.

### Project links

- [Source repository](https://github.com/LibreEvolve/libreevolve)
- [Issues and requests](https://github.com/LibreEvolve/libreevolve/issues)
- [Documentation in the repository](https://github.com/LibreEvolve/libreevolve/tree/main/docs)

## License

[MIT license](LICENSE).

<!-- showcase:credit:start -->
<!-- generated-by: github-showcase-skill v=1.0.0 std=ct-std-v1 -->
<p align="center"><sub>README styled with <a href="https://github.com/CompleteTech-Skills/github-showcase-skill">github-showcase-skill</a> by CompleteTech LLC · <a href="https://github.com/CompleteTech-Skills/github-showcase-skill#quick-start">Get the skill</a></sub></p>
<!-- showcase:credit:end -->

<!-- showcase:footer:start -->
<p align="center">
  <a href="https://www.complete.tech">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/CompleteTech-Skills/github-showcase-skill/main/assets/brand/logo-dark.png">
      <img src="https://raw.githubusercontent.com/CompleteTech-Skills/github-showcase-skill/main/assets/brand/logo.png" alt="CompleteTech LLC" width="200">
    </picture>
  </a>
  <br>
  Built by <a href="https://www.complete.tech">CompleteTech LLC</a> · Innovation at Every Integration
</p>
<!-- showcase:footer:end -->
