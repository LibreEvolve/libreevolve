# AGENTS.md

## Engineering-preview scope

This branch supports installation, bin-packing initialization and preflight,
bounded Codex OAuth Luna/high optimization, progress and cancellation,
saved-result inspection, HTML reporting, and independently validated export.
Keep the product labeled **engineering preview**.

The project is being expanded toward the full open-source AlphaEvolve
architecture (arXiv:2506.13131). The [roadmap](docs/roadmap.md) is the source
of truth for which parts of each epic are **available today** and which are
**planned**. A planned subsystem is not a capability until it lands here with
real, typed code and offline tests and the roadmap's "Available today" lists
are updated in the same change. Some research prototypes are developed outside
this public repository; do not describe them, or copy their internals, here
until they are contributed with tests.

## Architecture map

| Epic | Owns today | Where planned work lands |
| --- | --- | --- |
| Core Loop & Async Distributed | `core/loop.py`, `core/budget.py` (serial, bounded) | Async pipeline and distributed workers under `core/` |
| LLM Ensemble | `llm/ensemble.py`, `llm/codex_cli.py` (only built-in backend) | Optional provider adapters under `llm/` |
| Mutation Engines | `core/diff.py`, `core/string_edit_parser.py`, `core/candidate.py` | Further edit strategies under `core/` |
| Prompt Evolution | `core/prompt.py`, `core/meta_prompt.py` | Meta-prompt evolution under `core/` |
| Population/QD | `core/database.py`, `population/` | Descriptors and multi-objective archives under `population/` |
| Evaluation & Sandboxing | `core/evaluator.py`, `alpha_verify_worker.py` | Optional isolation runners |
| Math & Systems Benchmarks | `problems/examples/bin_packing/` | New tasks under `problems/examples/` |
| Multi-Language Runners | Python seeds and validators via `problems/loader.py` | Language runners behind the evaluator contract |
| Optional Plugins/ThetaEvolve | Python-only synthetic hint diagnostics in `plugins/gzero_coevolution.py` | Separately installed, optional plugins |
| Observability & Provenance | `core/provenance.py`, `alpha_report.py`, run artifacts | Lineage and comparison views over the same artifacts |

New providers, benchmarks and runners must be optional, keep provider SDKs out
of the core dependencies, and be testable offline with fixtures.

## Development

Use Python 3.12; on this Windows machine use `py -3.12`, not `python`.
The implementation uses dataclasses, Click, PyYAML, NumPy and scikit-learn.
Run the retained offline suite:

```bash
py -3.12 -m pytest tests/ --tb=short
py -3.12 -m build --wheel --sdist
```

See [development](docs/development.md) and
[release checks](docs/release-checklist.md). Never make model requests as an
incidental test. Automatic CI validates the offline suite and installed-wheel
workflow. Changes to account billing or paid provider tests require explicit
authorization.

## Runtime ownership and safeguards

- `core/loop.py` coordinates PromptSampler, the evaluator, ProgramDatabase
  and the bounded LLM adapter. Shared archive and accounting mutations are ordered.
- `llm/codex_cli.py` owns the OAuth subprocess and local process cancellation.
  The validated lane is `gpt-5.6-luna` with `high` reasoning.
- `alpha_report.py` owns reporting and verified export;
  `alpha_verify_worker.py` verifies candidates in a fresh local subprocess.
- `runs/` is ignored. Keep `manifest.json`, history, failure/quarantine JSONL
  streams, `archive_events.jsonl`, `llm_calls.jsonl`, `best_workspace/`
  and evaluator evidence consistent. See [artifact details](docs/run-artifacts.md).
- VALID_THRESHOLD = 0.0 is the pre-admission eligibility gate. A valid finite
  score at or above zero reaches ProgramDatabase.admit(), but MAP-Elites
  retention can still reject it with reason="not_improving_cell".
  Admission and sampling_eligible are distinct.
- Preserve original cancellation exceptions even when saving partial state fails.
  A fresh candidate check, not old metadata, is export authority.
- `config.seed` uses run-local random state, not process-global reseeding.
- Local subprocess execution is not a security sandbox. Keep held-out cases
  outside the editable workspace and out of prompts and stopping decisions.
- Subscription charges may be unknown; do not claim dollar caps, stopped remote
  billing, external usability, or fresh live evidence from offline tests.

Preserve dirty shared checkouts and unrelated work. Use isolated worktrees,
explicit staging, and exact-head verification for Git changes.
