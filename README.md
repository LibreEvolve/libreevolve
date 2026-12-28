![Icon of an open-top deep emerald bin packed with rectangular blocks and a golden square at its center, on a flat pale background](assets/intro.svg)

# LibreEvolve

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-mark.svg">
  <img src="assets/logo-mark-light.svg" alt="LibreEvolve" width="80" height="80">
</picture>

**Evolve code. Show the evidence.**

LibreEvolve is an **open-source workbench for inspectable code-evolution
experiments**. **Engineering preview: bounded Python bin-packing optimization
with Codex OAuth.**

It starts from a deliberately simple Python bin-packing heuristic, searches a
bounded local space of changes, and saves every candidate workspace and
evaluation so you can read the evidence yourself — before a fresh export check
re-runs the candidate you chose.

The product is an experiment you can examine, not a promise that every search
improves code. No improvement is a valid result. A successful named check is
not proof of universal correctness, optimality, security, or performance.

## What makes it worth inspecting

| | |
| --- | --- |
| **Bounded by design** | Local call, evaluation and runtime limits keep a run small enough to follow. They are not token or dollar caps, and subscription usage may stay unknown. |
| **Saved, not summarized** | Candidate workspaces, evaluations, archive events and LLM calls land in a run directory you can read. |
| **Honest by construction** | Run status, validity, quality, retention and usage stay separate, so a finished run is never mistaken for a win. |
| **Checked again before use** | Reports and exports re-run the selected candidate in fresh local subprocesses instead of trusting old metadata. |

## What is available today

- A source install for the public engineering-preview checkout.
- Local initialization and an offline task/evaluator preflight that makes no
  provider request.
- One documented model lane: Codex OAuth with `gpt-5.6-luna` and high
  reasoning. A local login does not prove account-specific model access.
- Bounded runs whose saved artifacts can be inspected with their status,
  validity, quality, retention and usage kept distinct.
- A local HTML report and an export that freshly checks the selected candidate
  on named training and held-out cases.

An approved inspectable example viewer is not included in this branch. The
seed-only flow in the quickstart is an onboarding check, not an optimization
result or live-model demonstration.

Additional providers, plugins, other benchmarks and experimental tools are
not capabilities of this public engineering preview until they land in this
repository with offline tests. Public, source-based
[research dossiers](docs/README.md#research) are documentation and do not imply an implementation or scientific reproduction.

## Where the project is going

LibreEvolve is being expanded toward an open-source implementation of the
architecture described in the AlphaEvolve paper
([arXiv:2506.13131](docs/research/2506.13131/source.md)). The direction is
organized into ten epics. The table separates what is **available today** on
`main` from **planned architecture** that is not yet a capability; the
[roadmap](docs/roadmap.md) holds the details.

| Epic | Available today | Planned architecture (not yet available) |
| --- | --- | --- |
| Core Loop & Async Distributed | Serial, bounded propose–evaluate–admit loop with local call/runtime limits, cancellation and run-local seeded randomness. | Asynchronous pipeline and distributed controller/worker evaluation. |
| LLM Ensemble | Ensemble scheduler (UCB1 or throughput/depth) and call ledger; the only built-in backend is Codex OAuth. Offline envelope contracts exist for other response formats but are not provider adapters. | Additional provider adapters and fast/strong model mixes. |
| Mutation Engines | SEARCH/REPLACE diff and full-rewrite modes over `EVOLVE-BLOCK` regions. | Further edit strategies and adaptive selection between them. |
| Prompt Evolution | Prompt sampler plus a local prompt database that selects prompt variants and records their rewards. | Model-written meta-prompt evolution. |
| Population/QD | Island model with migration and MAP-Elites retention behind one program database. | Richer descriptors and multi-objective archives. |
| Evaluation & Sandboxing | Staged local evaluator cascade; fresh-subprocess verification on named training and held-out cases. **Not a security sandbox.** | Container or VM isolation as an option, never assumed. |
| Math & Systems Benchmarks | One bundled Python bin-packing task. | Mathematical and systems tasks with honest evaluators. |
| Multi-Language Runners | Python seed programs and Python validators. | Runners for other languages. |
| Optional Plugins/ThetaEvolve | Python-only [synthetic hint diagnostics](docs/plugins.md#internal-synthetic-diagnostics). | Optional, separately installed plugins, including ThetaEvolve-style extensions. |
| Observability & Provenance | Run artifacts, archive and LLM-call logs, git/runtime provenance, HTML report, verified export and sanitized share export. | Dashboards, lineage views and cross-run comparison. |

Planned items carry no schedule, benchmark claim or live-model evidence.
Offline tests never stand in for a live run.

## How a run moves

1. **Seed.** Initialize the bundled bin-packing task and inspect its
   intentionally simple heuristic.
2. **Change.** Propose and evaluate bounded local changes — optionally through
   the Codex OAuth lane, after you authorize your own subscription use.
3. **Inspect.** Read the saved run. Completion, validity, training quality,
   retention and recorded usage are separate dimensions, so a finished run is
   not the same as a retained win.
4. **Verify.** Freeze your selection, then let a fresh export check it on named
   training and held-out cases and record its identity.

**Run the preview** through the [canonical quickstart](docs/alpha-quickstart.md).

## Start with the canonical quickstart

The complete clone, source-install, offline, seed-only and live authorization
path is maintained in [the engineering-preview quickstart](docs/alpha-quickstart.md).
It is the command source for the other docs; use a fresh destination whenever
the CLI says an output already exists.

Before authorizing subscription use, read [safety and scope](docs/safety.md)
and [how to read a result](docs/results.md). Candidate execution has host
access and is not a security sandbox. Local call and runtime bounds are not
dollar or hard-token limits; subscription charges and quota may remain unknown.

## Support boundary

The package metadata declares Python `>=3.11`. The documented reference route
uses Python 3.12 on Linux/WSL. Windows installation and offline checks are
documented, while native Windows Codex execution and external usability remain
unvalidated. See the support matrix in the [quickstart](docs/alpha-quickstart.md)
for the evidence boundary.

## Read, contribute and release

- [Documentation index](docs/README.md)
- [Quickstart and command reference](docs/alpha-quickstart.md)
- [Reading saved results](docs/results.md)
- [Safety and scope](docs/safety.md)
- [Saved artifact contract](docs/run-artifacts.md)
- [Contributing](docs/contributing.md)
- [Development checks](docs/development.md)
- [Roadmap and present/future boundary](docs/roadmap.md)
- [Release checklist](docs/release-checklist.md)

Contributions should preserve the engineering-preview scope, keep training and
held-out evaluation separate, and include focused offline tests. The project
does not advertise a public package-registry install; install from a checked-out
source tree as described in the quickstart.

## Project links

- [Source repository](https://github.com/LibreEvolve/libreevolve)
- [Issues and requests](https://github.com/LibreEvolve/libreevolve/issues)
- [Documentation in the repository](https://github.com/LibreEvolve/libreevolve/tree/main/docs)

[MIT license](LICENSE).
