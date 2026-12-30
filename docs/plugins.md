# Plugins

Engineering preview. Plugins are optional Python objects that observe a run
and can add prompt context. They cannot change archive admission: the
evaluator's fitness stays the only admission score. This page describes the
plugin API in `libreevolve.plugins` as it exists on `main`.

## Hook contract

A plugin subclasses `libreevolve.plugins.base.PluginBase`. Every hook is a
no-op by default, so a plugin overrides only what it needs.

| Hook | When `evolve()` calls it | Return value |
|---|---|---|
| `on_run_start(run_dir)` | Once, before the seeds are evaluated | Ignored |
| `on_seed_evaluated(program, score)` | After each valid seed is evaluated, before admission | Ignored |
| `on_generation_start(gen, db)` | Before the first proposal of generation `gen` (0-based) | Ignored |
| `on_prompt_build(parent, inspirations)` | While each mutation prompt is built | A `str` of extra prompt context; the default delegates to `build_extra_context()`, which returns `""` |
| `on_candidate_evaluated(program, score)` | After each generated candidate is evaluated, before admission | A finite number; the default delegates to `on_evaluated()`, which returns `score` unchanged |
| `on_generation_end(gen, best)` | After the generation's last proposal and any migration | Ignored |
| `on_run_end(best)` | On normal completion, including a budget stop | Ignored |

Two further methods, `prompt_context_metadata()` and
`run_artifacts_metadata()`, return dictionaries that `evolve()` records in the
run manifest. They are not lifecycle hooks.

Rules enforced by `libreevolve/core/loop.py`:

- Hooks run on the main thread in list order.
- **A hook exception aborts the run.** The aborted runtime record names the
  phase (for example `generation:3:plugin_on_generation_end`) and the original
  exception is re-raised. `on_run_end` is not called on that path, so "early
  stop" in the base-class docstring means a budget stop, not an abort.
- `on_prompt_build` must return a `str`, or the run fails with `TypeError`.
  Non-empty texts from all plugins are joined with a blank line and passed to
  the prompt as context. A size and SHA-256 record for each plugin's text is
  stored in the candidate's `metadata["plugin_context"]`.
- Scores returned by `on_candidate_evaluated` are chained through the plugins
  in order. A non-numeric or non-finite return is ignored and recorded as
  `invalid_plugin_score`; it does not abort the run. A hook that mutates the
  program's `fitness`, `evaluation` or `metrics` fails the run. The adjusted
  score feeds only the prompt-database reward (policy
  `plugin_score_feeds_prompt_reward_only`), never admission. Seed observers
  cannot change fitness, metrics or evaluation; their return values are ignored.
- `evolve()` rejects a plugin list that is not a sequence, holds an object
  that is not a `PluginBase`, or holds the same instance twice.
- A resumed run starts plugins fresh: `plugin_state` is listed in
  `EVOLVE_RESUME_UNSUPPORTED_SURFACES` in `libreevolve/core/evolve_resume.py`.

## Enabling plugins

From the CLI, `--plugins NAME` (short form `-p`, repeatable) enables a built-in
plugin with its default options on `run` and `resume`:

```bash
python3 -m libreevolve run PROBLEM_DIR --plugins causal --plugins modular
```

The CLI takes names only: it cannot pass plugin options, and it refuses the
`entry_point` kind. There is no `plugins:` key in `config.yaml`. To pass
options, call `evolve()` from Python with plugins built by
`libreevolve.plugins.registry.load_plugins()`:

```python
from libreevolve.plugins.registry import load_plugins

plugins = load_plugins(
    ["causal", {"name": "ttt_rl", "options": {"opt_in": True, "export": True}}],
    run_dir=run_dir,
)
```

A spec is either a label string or `{"name": ..., "options": {...}}`.
`validate_plugin_specs()` checks specs without building plugins. Unknown
labels, unknown options and wrongly typed values raise
`PluginRegistryError`. Plugins need no optional dependency extra.

## Built-in plugins

The registry lists four built-in labels. Each records the paper that inspired
it. None of them reproduces that paper's method, and the docstrings say so.

### `causal`

`CausalPlugin(history_limit=500)` attributes the score change over the parent
to simple regular-expression "factors" found in the diff, then adds a
`[CAUSAL GUIDANCE]` block that names the most promising factor using a UCB1
bandit. It keeps a bounded in-memory history, writes no files and makes no
model or network calls. It returns scores unchanged. Inspiration:
CausalEvolve; it is not that paper's causal scratchpad.

### `modular`

`ModularPlugin` takes no options. It always adds a fixed
`[MODULAR DECOMPOSITION]` block asking for `generate_config`, `improve` and
`perturb` methods. It does not enforce that interface, run ImprovEvolve's
loop, adjust scores, write files or make model calls.

### `deep_research`

`DeepResearchPlugin` **makes real network requests.** On generations where
`gen >= 1` and `(gen - 1) % search_every == 0`, it builds a lexical query from
the best program's identifiers and metric names and queries the public arXiv
API over HTTPS (15 s timeout, 1 MB response cap). Provider errors are recorded
as events and never stop the run. A query that would reveal held-out evidence
is not sent. A summary reaches the prompt only after the held-out and
semantic-boundary checks pass, and it is wrapped in
`BEGIN_UNTRUSTED_RETRIEVAL_EVIDENCE` / `END_UNTRUSTED_RETRIEVAL_EVIDENCE`
markers. With an `artifact_dir` (by default
`<run_dir>/plugin_artifacts/deep_research` when loaded with a `run_dir`) it
writes one `retrieval-<gen>-<sha16>.json` file per search.

Options: `search_every`, `max_results`, `max_events`,
`source_ranking_policy` (`provider_order_retained_v1` or
`query_overlap_score_desc_v1`), `artifact_dir` and `problem_dir`. Ranking is
lexical only, and token-overlap grounding does not check what a source means.
It makes no model requests and does not implement DeepEvolve's debugging loop.
The offline tests inject fake search functions; they are not evidence of live
retrieval quality.

### `ttt_rl`

`TTTRLPlugin` is an explicit opt-in data exporter, not a trainer. With
`opt_in: true` it collects redacted, truncated
`(prompt, response, reward)` trajectories, where the reward is the clipped
score minus a duplicate penalty. With `export: true` it writes
`trajectories.jsonl` (and `trajectories_invalid.jsonl` for rejected rows) to
`log_dir`, or `<run_dir>/ttt_rl` by default. Setting `export` without
`opt_in` raises `ValueError`. Other options: `train_every`,
`max_trajectories`, `max_field_chars`, `max_total_chars`, `clip_min` and
`clip_max`. It ships no trainer, starts no server, opens no network connection
and makes no model request. Because the CLI cannot set options, `--plugins
ttt_rl` runs with `opt_in` false and collects nothing. `TTTRLPlugin` is not
re-exported from `libreevolve.plugins`; import it from
`libreevolve.plugins.ttt_rl`.

## Internal synthetic diagnostics

`GZeroCoevolutionPlugin` in `libreevolve.plugins.gzero_coevolution` is an
experimental Python-only hook, not a registry entry. Its caller injects a
zero-argument proposer returning a list of `{ "case": str, "hint": str }`
objects and a generator accepting `(case, hint_or_none, probe)`. The generator
returns a Boolean for `pass`, `fail`, and `case` probes. The first two are
scripted controls expected to return true and false; each probe is repeated
under each hint condition. A case is rejected when controls fail, labels are
invalid, or repeats disagree. Callbacks must use synthetic public material and
implement the control probes; the plugin does not send candidate or held-out
material to them. Callbacks are trusted code, not a sandbox.

The hook bounds the number of proposals processed per evaluation and the length
of each case and hint. For each evaluation, only complete, valid `case` pairs
count toward non-triviality. If their labels across both hint conditions are
all true or all false, the hook rejects each such pair as `trivial_batch`.
Scripted controls and previous evaluations do not count. A mixed batch keeps
all valid pairs, including those where the hint had no effect.

Metadata contains only counts, coverage (paired cases divided by all proposed
cases, including rejected and excess cases), and `hint_delta` (the mean of
hinted minus unhinted pseudo-labels across accepted pairs). With no accepted
pairs, `hint_delta` is null and coverage is zero. Counts reset at run start.
Neither the controls nor the batch check establishes that pseudo-labels are
correct. The plugin returns the evaluator score unchanged, retains no raw
responses or cases, and performs no model requests or training.

## Third-party plugins

The `entry_point` kind loads a `PluginBase` subclass that another installed
package declares in the `libreevolve.plugins` entry-point group:

```python
load_plugins([{
    "name": "entry_point",
    "options": {
        "group": "libreevolve.plugins",
        "name": "example_plugin",
        "constructor_options": {"threshold": 3},
    },
}])
```

The name must resolve to exactly one entry point, and validation imports the
target, so only install plugins you trust. The target is built as
`target(**constructor_options)`. A target can declare a
`libreevolve_constructor_option_schema` class attribute to type its options;
without one, the options only need to be manifest-safe JSON. LibreEvolve
itself declares no entry points in this group.

`load_plugins()` checks the whole list before calling any constructor.
Malformed schemas and invalid distribution versions raise `PluginRegistryError`.
A declared package version must be a PEP 440 string without whitespace.
`plugin_entry_point_spec(plugin)` returns the `libreevolve.plugin_entry_point.v1`
record, including the constructor option policy and the original package
version and its SHA-256 digest. If the distribution or its version is missing,
the distribution status is `unavailable`. The record includes supplied option
values, so do not put secrets in constructor options.

For an entry-point instance returned by `load_plugins()`, run provenance
includes an `entry_point` summary: schema, group, name, constructor option
policy and distribution identity. Names and versions use the usual plugin
redaction and length limits; the distribution digests cover the original
strings. The summary omits constructor options, schema values and installer
diagnostics. An instance, class or module `__version__` still takes precedence
(in that order). Otherwise the validated package version supplies `version`
with source `entry_point_distribution`, or the status stays `missing` if no
version is available.

Plugin code runs in the LibreEvolve process with the same host access as the
rest of the run. It is not a security sandbox.
