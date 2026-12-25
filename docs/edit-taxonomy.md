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
