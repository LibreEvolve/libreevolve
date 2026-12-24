# `sorting_ttt_rl`: legacy history-only trace

This is a **legacy history-only trace**, not a current run directory. It holds
only `history.jsonl` and `best.py`, with none of the current artifact set
described in [run artifacts](../../../docs/run-artifacts.md): no
`manifest.json`, `archive_events.jsonl`, `llm_calls.jsonl`,
`prompt_history.jsonl`, `failure_history.jsonl` or `best_workspace/`.
`libreevolve show` reads it through its legacy path and reports
`legacy history-only (manifest.json missing)`. It is not a frozen-contract
record, not fresh live evidence and not a reproducible run.

## Provenance

Copied from the private experimental repository's
`examples/runs/sorting_ttt_rl/`. It was a run of the `sorting` problem with
the experimental engine of that time, using its SEARCH/REPLACE diff prompt.
The trace does **not** record which model, provider, settings or date produced
it, so the **producing model is unverified**. The name suggests a test-time
training or reinforcement-learning experiment, but nothing in the trace shows
that either. Treat it as an archived trace from an unknown model. It is not
evidence about any named model, and nothing in this repository's offline
tests calls a model to produce or check it.

## Sanitization

Each row keeps only `id`, `code`, `fitness`, `generation`, `parent_id`,
`lineage` and `metadata.prompt`/`metadata.diff`. The original random 32-hex
program ids look like secrets to detect-secrets and JSONL cannot carry an
allowlist pragma, so they were renamed `sort-legacy-00` through
`sort-legacy-55` in file order, with `parent_id` and `lineage` rewritten to
match. No other value changed. There are no timestamps, hostnames, paths,
account details, keys or provider request ids. `tests/core/test_sorting_examples.py`
checks this.

## Contents

There are 56 records over generations 0 to 54. The seed is an already-correct
bubble sort (fitness 1.0), and it is `best.py`. Later rows drift between
equally correct implementations (`lst.sort()`, `sorted(lst)`, copy variants)
at constant fitness.

## Legacy fitness values

The fitness numbers come from the experimental scorer, not the current
`sorting` validator. The meanings below are inferred from the rows; the
experimental scorer's constants are not recorded in the trace.

| Fitness | Meaning in the archived trace |
| --- | --- |
| `1.0` | Every experimental case passed. |
| `-0.2` | The applied diff left code that does not compile (an `IndentationError`). |
| `-0.4` | The SEARCH block did not match, so the parent's code was kept unchanged and penalized. |

The test suite re-scores each compilable row with the current validator
offline and leaves the archived numbers as recorded.

## How to inspect

```bash
python -m libreevolve show examples/runs/sorting_ttt_rl
```
