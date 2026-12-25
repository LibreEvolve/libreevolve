# Graceful graph labeling (engineering preview)

Implement `solve(graph)` to assign distinct integer labels in `0..m` to the
vertices of an undirected graph with `m` edges. A graceful labeling induces
exactly the edge differences `1..m`.

```sh
libreevolve init --problem graceful_labeling ./graceful-task
libreevolve benchmark verify graceful_labeling
```

The public cases include paths, a star and caterpillars with shuffled vertex
indices. The seed walks a caterpillar's spine, labels the leaves at each stop,
and assigns opposite sides labels from opposite ends of the range. It
already solves the public cases. Its fallback for other graph shapes is
vertex order.

The search score is the mean distinct-weight fraction. A second metric,
`exact_graceful`, is 1 only when every graph is labeled gracefully. The
reference CLI requires exact success across all public cases. All arithmetic
uses Python integers, and boolean, repeated or out-of-range vertex labels
are rejected.

The separate held-out evaluator is for an explicitly supplied callable after
search. Its larger trees and complete bipartite graph stay outside scaffolded
tasks and the public reference bundle. Bundled holdout cases are public
repository content. Direct evaluation of a candidate runs its code locally.
