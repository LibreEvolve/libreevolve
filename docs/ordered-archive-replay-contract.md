# Ordered archive replay example

`libreevolve.tools.ordered_archive_replay.replay` is a standalone in-memory
contract demonstration. It starts with an empty archive and applies events in
one contiguous sequence across admissions and migrations. Snapshots carry an
identifier and finite score. Each cell retains the highest score; ties do not
replace it. Migrations copy the snapshot currently at a named source cell.
Recorded outcomes must match the computed insert, replacement, or no-op.
Missing snapshots, invalid records, sequence gaps, source or outcome mismatches,
and a mismatch with the required final mapping raise `ReplayError`. The input
mappings and caller-owned state are not modified.

This deliberately small contract does not authenticate evidence: a coherent
rewriting of the stream and expected result cannot be detected without a trusted
external record. Sequence numbers and the final mapping detect gaps, reordering,
and divergence only when those supplied records retain independent integrity.
It does not restore persisted archives, integrate with the product runtime, or
prove recovery of any real run. Runtime integration needs its own specification
and validation. The tests use wholly fictional snapshots and cells.

Run: `python -m unittest discover -s tests/tools -p test_ordered_archive_replay.py`.
