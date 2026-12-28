# Edit-taxonomy analysis (engineering preview)

`libreevolve.tools.evotrace` reads a saved run's `history.jsonl` and gives each
parent-to-child edit one label. It is analysis only. It makes no model
request, changes nothing in the run directory, and has no effect on
evolution.

```bash
python -m libreevolve.tools.evotrace runs/<problem> --out-dir analysis/
```

Without `--out-dir`, it prints a Markdown summary (`--format csv` or
`--format json` print the other forms instead). With `--out-dir`, it writes:

| file | content |
|---|---|
| `evotrace_report.json` | the `libreevolve.evotrace_report.v1` record |
| `evotrace_edges.jsonl` | one `libreevolve.evotrace_edge.v1` row per edge |
| `evotrace_summary.md` | class counts, outcome associations and cycling totals |
| `evotrace_class_counts.csv` | class counts per generation |

## Taxonomy `libreevolve.edit_taxonomy.v1`

The nine classes are `structural_rewrite`, `algorithmic_refinement`,
`constant_retuning`, `hyperparameter_tweak`, `dead_code_churn`, `reversion`,
`bugfix`, `refactor` and `cosmetic`. An edit that cannot be labelled gets
`unclassifiable` with one of these reasons: `no_change`, `missing_source`,
`missing_parent`, `non_python_change`, `child_syntax_error` or
`parent_and_child_syntax_error`. The module docstring documents the rules
and the order they apply in. They use line diffs and Python AST
comparisons only.

The report counts classes:

- over generations;
- by island (the admission event's `island_id`, or `unassigned`);
- by model and by LLM call role, both from the per-proposal lineage;
- along each root-to-leaf parent chain.

For each class it also counts improved, regressed, unchanged and unknown
outcomes. These are observational associations, not evidence that a class
caused an improvement.

Cycling follows the byte-level definition in the EvoTrace paper. An added
line is a reintroduction when an earlier edit on the same parent chain
deleted the identical line. It is oscillating when it is reintroduced and
then deleted again.

## Compatibility and limits

- Parent links come from the phylogeny graph (`libreevolve.population.lineage`).
  Runs saved before `proposal_lineage` records existed still load: lineage is
  derived from `parent_id` (`lineage_sources.derived`). Unknown parents,
  lineage cycles and unreadable rows are listed under `issues` rather than
  stopping the analysis.
- Ratios are integer basis points and fitness deltas are rounded to nine
  digits. Output is sorted JSON with LF line endings, so the same input gives
  byte-identical files on every platform.
- The labels are rule-based and single-label. They are not the EvoTrace
  paper's multi-label LLM-judge labels (arXiv:2605.20086), and nothing here
  is comparable with that paper's reported numbers.
- A `libreevolve show` integration and a CLI subcommand are follow-ups.

## Private winning-lineage diff exhibit

A separate offline exporter reconstructs the recorded winner's primary-parent
chain and writes source-bearing JSON and Markdown to a new private directory:

```bash
python -m libreevolve.tools.lineage_diff_export RUN --out-dir PRIVATE_EXHIBIT
```

It uses `runtime.best_artifact_export.validator_boundary_binding.best_program_id`
from a completed best-artifact export. The exporter requires a v1 binding
with `validator_boundary_verified` set to `true` and recomputes the full
binding from the saved policy and evaluation evidence. The recorded binding
must match. It follows history
`parent_id` links to a generation-zero seed, excluding sibling branches and
inspiration links. Duplicate IDs, cycles, missing ancestors, inconsistent
lineage and missing saved source stop the export. Recorded ancestor lists,
root IDs, seed status, archive admission IDs and primary parents in v1 prompt
snapshots and crossover records must agree with the reconstructed chain.
Seed IDs can appear only at the root. Generated IDs require a parent and
must encode the history generation. Legacy opaque IDs remain supported.

The exporter checks recorded seed digests even without a cache record or
file inventory. It hashes the saved primary path, text files and static file
metadata. The observed digest, validation pin, proposal `seed_digest` and
`seed_sha256` in history and the manifest entry identified by `seed_index`
must match that hash when supplied. If validation records
`seed_workspace_mutated`, the original pins must agree with each other and
differ from the required observed digest. The saved workspace must match
that observation.

Versioned rows must include a saved file map and identify its primary file.
When both `code` and a file map are saved, `code` must
match the primary file (defaulting to `main.py` for unversioned rows without
a primary). Only unversioned rows can fall back to `code` alone.
Seed indices in history metadata and `seed_validation` must be nonnegative
integers and agree when both are present. Either index selects the entry in
`problem.seed_sources` when the manifest supplies that list. The selected
entry's index must agree if present. The exporter checks the file list,
file count and primary file in both history metadata and that entry against
the saved seed, even without digests. Primary files must agree across records,
including the legacy default when checking `code`. For legacy file maps
without `code` or a top-level primary path, digest checks use the primary
path from the inventories when available.

Each supplied v1 evaluation cache or duplicate-work
attempt digest must match the current row's primary path, text files and
static file metadata. A cache hit's `stored_workspace_sha256` describes the
original evaluation and may differ. The exporter never reads the current
workspace as a replacement and does not execute candidate code.

Each chronological step contains unified file diffs, the existing rule-based
edit classification, a fitness delta, and deltas for finite numeric metrics
present on both sides. Fitness and shared metrics must agree with any
copies in the saved evaluation. Legacy evaluations may omit these fields,
and history may include additional derived metrics. Deltas subtract the
parent value from the child value. When available, the exporter checks
the parent baseline and numeric parent fitness in v1 prompt snapshots
against the linked parent. Numeric `backend_reward.raw_improvement` must
match the loop’s unrounded subtraction. Clipping and penalties affect
the reward and do not change this comparison.
Integer pairs retain exact differences. Floating-point differences are rounded
to nine decimal places. If float subtraction overflows, the exporter computes
the exact difference and writes it as an integer. For mixed integer and
floating-point operands, the exporter subtracts exactly before rounding.
If a rounded fractional delta exceeds floating-point range, the export
fails before writing either exhibit. Missing or nonnumeric metrics are
omitted. Matching names alone do not establish matching units, evaluator
versions, or optimization direction.
The exhibit is observational and does not independently verify acceptance,
fitness, or source provenance.

Diffs use LF as the line boundary and preserve other separators as content.
Markdown code fences keep identifiers, paths, metric names and source literal.
Both outputs contain candidate source. Keep the destination private and outside
public share bundles; the exporter does not publish, sanitize, or add content
to public records. Protect the destination according to local access rules.

## Portable trace projection

`libreevolve.tools.trace_export.export_run_jsonl(run_dir)` returns a JSONL
string without writing files; `export_history_jsonl(rows)` accepts history rows
in memory. Each `libreevolve.trace_projection.v1` row represents one program,
including roots. Program IDs, root IDs, parent IDs, file IDs and metric IDs are
opaque, deterministic labels local to the complete input. Sorting by original
identity assigns these labels; adding a program, file or metric can renumber
them. They are not cross-run identities.

The file reader rejects repeated JSON field names, including in nested objects,
and non-finite JSON numbers.
Before returning any rows, the exporter checks the complete graph for duplicate
identities, invalid or absent parents, cycles and conflicting lineage evidence.
It derives missing legacy ancestry from the primary parent graph. When both
are present, a seed's recorded `seed_digest` must match
`metadata.seed_validation.pinned_workspace_sha256`.

Parent IDs supplied in `metadata.parent_selection.selected_program_id` and
`metadata.causal_reward_baseline.parent_id` must match the history parent.
This also applies to every parent-role ID in a v1
`metadata.prompt_diagnostics.prompt_context_snapshot` and to
`primary_parent_id` in a v1 `metadata.prompt_diagnostics.crossover_context` or
`metadata.crossover_decision`. If supplied, `metadata.archive_admission.program_id`
must match the history row ID. Recorded parent and inspiration selection
strategies must agree with the corresponding selection metadata when both
are supplied. This includes the inspiration strategy in v1 metric diversity
records and v1 inspiration provenance. Overlapping recorded and derived
template choices and policy digests must agree.

A v1 crossover must identify exactly one partner and the same partner across the decision, prompt
context, `metadata.secondary_parent_ids` and any `secondary_parent` roles
that name it. Secondary parents must be distinct from the primary parent
and child and belong to the same or an earlier generation. Point-mutation
fallbacks have no secondary parent. Only the primary parent determines the
exported `parent_id` and `root_id`.

For a cache hit, the v1 `metadata.duplicate_work_lineage.attempt` describes
the current proposal. Its supplied program ID, parent, full ancestor chain
and generation must match the history graph. The cached
`original_evaluation` can come from a different parent or run. Supplied source
identities, source generations and current workspace digests must agree across
records. The original workspace digest must match the stored digest, or the
current digest if the stored digest is absent. The stored and current workspaces
may differ. Resolved local sources participate in cycle checks, must belong to
the same or an earlier generation, and must match the supplied source generation
and ancestry. External sources do not create local edges.

Supplied generations must be non-negative integers. A call ID may appear
only once per proposal. Across proposals it must identify the same normalized
call. Backend indices must be non-negative integers and agree across history
metadata, including `backend_reward.backend_idx`, recorded lineage, cache
attempts and the last mutation or unlabelled call wherever supplied.
This includes proposals sharing a producing call ID even when the call omits
its backend.

Each inspiration must identify another program from the same or an earlier
generation, regardless of input row order. Recorded positions must count
from zero in sequence. All full `selected_program_ids` lists in the selection
and both v1 metric diversity records must agree in order with each other and
with recorded inspirations, including an explicit empty list. Legacy histories
may omit the list. A `visible_program_ids` list may include only a
subset of the selection. Both copies must agree on the visible set when
supplied. Metric records must refer to visible programs, or to selected
programs when only the selection is available. Any recorded generation
must match the referenced program. Snapshot inspirations and provenance roles
must belong to the final selection when supplied. The loop retains sampler
roles for the pre-filter pool and lists up to 20 filtered IDs. Filtered sampler
roles and metric leaders still require valid references and participate in
cycle checks.

For each inspiration, a known recorded `prompt_visible` must agree with the
v1 prompt snapshot. Any `included: true` entry for that inspiration counts
as visible. A truncated snapshot leaves visibility unknown for missing IDs.
The cycle check combines primary and secondary parents with all inspiration
references, including those found only in roles, metric diversity records
or snapshots, even when omitted from the rendered prompt. It also checks
prior edits identified by v1 `semantic_delta_child` snapshot entries and
`semantic_delta_context.rendered_child_ids`. Each must reference another
program from the same or an earlier generation, even with a truncated snapshot.
Snapshot delta IDs must match supplied rendered-child positions.

Recorded `prompt_program_id` and `prompt_sha256` must agree with
`metadata.prompt_program_id` and `metadata.prompt_diagnostics.prompt_sha256`
where supplied, even without call records. The same checks cover the prompt
program on cache attempts and rendered prompt digests in retention and v1
metric diversity records. Individual calls may have distinct request digests.
Legacy histories may omit prompt evidence.

The projection maps EvoTrace edge `edit_class` and `unclassifiable_reason` to
child rows, with null on roots. Source workspaces follow EvoTrace's `files` or
`code` selection. Changed files carry only opaque IDs, added/deleted line counts
and added/deleted/modified status; missing source yields null changes. Metric
names become opaque IDs and only finite numeric values are retained; integer
values are preserved exactly, while fitness is finite or null. Island IDs come from the same admission/metadata precedence as
EvoTrace. Model attribution comes from recorded or derived proposal lineage:
only the explicitly recognized public model `gpt-5.6-luna` is named and all
other model names become `unknown`. No prompts, source, paths or arbitrary
metadata are emitted. Numeric values and structural counts still reveal
information about a run, so review a projection before sharing it.

This is a LibreEvolve-specific schema inspired by existing EvoTrace fields; it
has not been validated against an external schema or dataset. Command
registration and output path handling remain separate work.
