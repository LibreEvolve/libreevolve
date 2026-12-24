# Example runs

This folder holds curated, archived run traces that are checked into Git for
illustration. New runs go in the ignored `runs/` directory.

## Archived traces are not current run directories

These are **legacy history-only traces**. Each contains only `history.jsonl`
and `best.py`. They have none of the current artifact set described in
[run artifacts](../../docs/run-artifacts.md): no `manifest.json`,
`archive_events.jsonl`, `llm_calls.jsonl`, `prompt_history.jsonl`,
`failure_history.jsonl` or `best_workspace/`. `libreevolve show` reads them
through its legacy path and reports `legacy history-only (manifest.json missing)`.
They are not frozen-contract records, not fresh live evidence, and not
reproducible runs.

## `hello_world_ensemble/`

**Provenance.** This trace is copied from the private experimental
repository's `examples/runs/hello_world_ensemble/`. It was a run of the
`hello_world` problem with the experimental engine of that time, using its
SEARCH/REPLACE diff prompt. The trace does **not** record which model,
provider, settings or date produced it. Three responses are free-form prose
instead of diffs, which suggests a real language model rather than a scripted
mock, but we cannot verify that. Treat it as an archived trace from an unknown
model. It is not evidence about any named model, and nothing in this
repository's offline tests calls a model to produce or check it.

**Sanitization.** Each row keeps only `id`, `code`, `fitness`, `generation`,
`parent_id`, `lineage` and `metadata.prompt`/`metadata.diff`. The original
random hex program ids were renamed to `hw-legacy-00` through `hw-legacy-10` in
file order, and `parent_id` and `lineage` were rewritten to match. No other
values changed. There are no timestamps, hostnames, paths, account details, keys
or provider request ids. `tests/test_examples.py` checks this.

**Contents.** There are 11 records. The seed (`Hi {name}`) fails. The first
mutation, in generation 0, produces the correct `Hello, {name}!`, which is
`best.py`. Later rows show failed variants and repeated correct programs.

**Legacy fitness values.** The fitness numbers come from the experimental
scorer, not the current `hello_world` validator:

| Fitness | Meaning in the archived trace |
| --- | --- |
| `1.0` | All experimental greeting cases passed. |
| `-0.1` | The candidate was invalid. The experimental validator treated any wrong greeting as invalid. The current engine also gives `-0.1` to invalid candidates. |
| `-0.4` | The response had no SEARCH/REPLACE block, so the parent's code was kept and penalized. These rows repeat the correct program's code with a prose response in `metadata.diff`. |

Under the current `hello_world` validator, a wrong but well-formed greeting such
as the seed is valid with score `0.0`. Re-scoring this trace would change the
`-0.1` rows. The test suite re-scores each row's code with the current
validator offline but leaves the archived numbers as recorded.

## `sorting_ttt_rl/`

A legacy history-only trace of the `sorting` problem from the private
experimental repository: 56 records of neutral drift between equally correct
implementations. Its producing model is unverified. Provenance, sanitization
(ids renamed `sort-legacy-00` to `sort-legacy-55`) and the legacy fitness
values are documented in [its README](sorting_ttt_rl/README.md).

## How to inspect

```bash
py -3.12 -m libreevolve show examples/runs/hello_world_ensemble
py -3.12 -m libreevolve show examples/runs/sorting_ttt_rl
```
