# Problem format

Engineering preview. A problem is a directory that
`libreevolve.problems.loader.load_problem()` reads. `libreevolve init
--problem NAME DEST` copies a bundled one, and `libreevolve problems` lists
the bundled names. This page describes the layout the loader accepts on
`main`.

## Layout

```text
my_problem/
  task_description.txt     required: non-empty task text for the prompt
  metrics.yaml             required: declared metrics
  validate.py              required unless every stage is embedded_evaluate
  config.yaml              optional: Config overrides (see configuration.md)
  initial_programs/        required: one or more seeds
    seed.py                  a single-file seed, or
    baseline/                a multi-file seed workspace
    seed_policy.yaml         optional: seed selection and digests
  context/                 optional: reference text for prompts
    context.yaml             optional: context manifest
  held_out/                optional: held-out evidence, never prompted
```

The loader rejects a problem directory that is a link. Required files must be
regular files, not links. A missing one raises `FileNotFoundError` naming the
file. There is no `evaluator.py`, `problem.yaml` or prompt-template file: the
evaluator is always `validate.py` (or code embedded in the candidate).

## `task_description.txt`

UTF-8 text that tells the model what to improve. An empty or whitespace-only
file is rejected.

## `metrics.yaml`

The only top-level keys allowed are `metrics`, `constraints` and
`fitness_aggregation`. `metrics` is a non-empty list. Each metric accepts:

| Key | Default | Meaning |
|---|---|---|
| `name` | required | Metric name that `evaluate` must return |
| `direction` | `maximize` | `maximize` or `minimize` |
| `primary` | `false` | At most one metric may be primary |
| `bounds` | `[0.0, 1.0]` | Range used to normalize the primary metric to [0, 1] |
| `source` | `evaluator` | `evaluator` or `final_fitness`; the primary must be `evaluator` |
| `weight` | `1.0` | Used by weighted aggregation |

The primary metric is the one marked `primary: true`, or the first metric when
none is marked. `is_valid` is reserved and cannot be declared. `constraints`
entries take `metric` plus optional `min`, `max` and `name`.
`fitness_aggregation` is a method name (`mean`, `weighted`, `chebyshev` or
`lexicographic`) or a mapping with `method` and, for lexicographic
aggregation, `order` and `resolution`. Without it, fitness is the normalized primary metric. See
[multi-objective scoring](multi-objective-scoring.md).

The bundled `bin_packing` example declares:

```yaml
metrics:
  - name: quality
    direction: maximize
    primary: true
    bounds: [0.0, 1.0]
  - name: total_bins
    direction: minimize
    primary: false
    bounds: [0.0, 10000.0]
```

(It declares two more count metrics; see its `metrics.yaml`.)

## `validate.py` and the evaluate contract

The default stage mode, `external_validator`, imports `validate.py` in a fresh
local Python subprocess and calls its `evaluate` function. The function must
be a plain synchronous function with positional parameters. It may take one,
two or three of `(code, workspace, stage)`: the candidate's primary source
text, the path of the materialized candidate workspace, and the stage
definition. From `bin_packing/validate.py`:

```python
def evaluate(code: str) -> dict:
    """Search entry point: training only, with no holdout metrics."""
    return _evaluate(code, training_cases())
```

`evaluate` returns a dict with string keys holding exactly:

- every declared evaluator metric, as a finite real number;
- `is_valid`, as a bool;
- optionally one of `outputs` or `program_output` (strict JSON);
- optionally `descriptors`, only when a descriptor space is declared.

Anything else fails the candidate with a typed reason such as
`missing_declared_metrics`, `undeclared_metrics`, `invalid_is_valid` or
`nonfinite_metric` (contract `libreevolve.evaluate_io.v1` in
`libreevolve/core/evaluator.py`). The evaluator does not return `fitness`:
LibreEvolve computes fitness from the primary metric (or the aggregation).

The evaluator subprocess runs with the same host access as the user. It is not
a security sandbox, so use trusted problems only.

## Evaluation stages

`eval_stages` in `config.yaml` turns evaluation into an ordered cascade; see
[evaluation cascade](evaluation-cascade.md). Each stage takes a `mode`:

- `external_validator` (default): call `validate.py` as above.
- `embedded_evaluate`: call an `evaluate(eval_inputs)` function defined in the
  candidate itself, with the stage's `eval_inputs`. `validate_path` is not
  allowed in this mode. The `embedded_evaluate_math` example uses it and has no
  `validate.py`.
- `candidate_runner`: build and run a non-Python candidate through a declared
  `language_runner` (and optional `build_system`); see
  [candidate build inputs](language-build-metadata.md). This is the only mode
  that applies `external_command_policy`; see
  [external command policy](external-command-policy.md).

Stage names `diff`, `syntax` and `validate` are reserved, and unknown stage
keys are rejected. The global `eval_timeout_sec` (default `10.0` seconds)
applies unless a stage sets `timeout_sec`.

## Seeds: `initial_programs/`

- Each top-level `*.py` file becomes a single-file seed whose primary file is
  that file.
- Each top-level directory becomes a multi-file seed workspace. Its primary
  file is `primary_file` from `seed_policy.yaml` when set, otherwise `main.py`,
  then `seed.py`, then the first `*.py` file in sorted order.
- Other top-level files are skipped. Dot-entries and `__pycache__` are skipped
  unless listed in `include`. Links are rejected. Non-UTF-8 files inside a
  workspace are kept as immutable binary static files.
- If no seed is found, loading fails with "No seed programs".

`initial_programs/seed_policy.yaml` (or `.yml`) accepts `include`, `exclude`,
`primary_file`, `seed_digests` and `require_seed_digests`. A digest mismatch
raises `SeedDigestError`; see [seed digests](seed-digests.md).

### Evolve blocks

A seed can mark editable regions:

```python
# EVOLVE-BLOCK-START solve
def solve(values):
    return sorted(values)
# EVOLVE-BLOCK-END
```

A name after `EVOLVE-BLOCK-START` is optional. Comment prefixes `#`, `//`,
`/*`, `*` and `<!--` are accepted for non-Python files. When markers are
present, only text inside the regions may change; changing anything outside
them, including the marker lines, fails as a `skeleton_violation`. Malformed
markers in a seed fail at load time.

## `context/`

Optional reference material for prompts, loaded by
`libreevolve.problems.context_loader`. Text files with `.md`, `.py` or `.txt`
extensions are read; `.pdf` needs `excerpt_policy: bm25_chunks` and the `pdf`
extra. An optional `context/context.yaml` accepts `include`, `exclude`,
`max_chars_per_source`, `max_bytes_per_source`, `max_total_bytes`,
`max_context_entries`, `max_context_depth`, `on_source_failure` (`error` or
`skip`) and `excerpt_policy` (`head` or `bm25_chunks`). Context is redacted
and size-bounded, and copies of held-out files are rejected.

The optional `source_roles` mapping assigns a role to an exact, portable
context-relative filename, for example:

```yaml
source_roles:
  notes/math.md: equations
  guide.txt: human_instructions
```

Allowed roles are `human_instructions`, `equations`, `code_snippets`,
`literature_pdfs`, and `background_references`. Undeclared sources remain
unlabelled. Roles appear in source provenance and prompt headers; they do not
change source selection or budgets. Excluded sources are not loaded.

## Held-out evidence

Keep held-out cases outside the editable workspace and out of prompts and
stopping decisions. LibreEvolve supports two patterns:

- A `held_out/` directory (`libreevolve/core/evidence_partition.py`). It is
  hashed before seeds are read and checked for leaks: seeds, the task
  description and context must not overlap or copy it, evaluator data must not
  resolve into it, and no declared metric name may contain `heldout` or
  `holdout`.
- A separate function in `validate.py` that search never calls, as
  `bin_packing` does with `evaluate_holdout`.

These checks catch accidental leaks. They do not stop candidate code that
deliberately reads the host filesystem, because local execution is not a
security sandbox.

## Bundled examples

`libreevolve problems` lists every directory under
`libreevolve/problems/examples/` that has an `initial_programs/` directory.
`bin_packing` is the validated engineering-preview task. `workspace_math` shows
a multi-file seed with evolve blocks and `seed_policy.yaml`.
`embedded_evaluate_math` shows a candidate-embedded evaluator. Other examples
are offline-tested fixtures, not evidence of live optimization results.
