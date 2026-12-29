# Graph crossing minimization (engineering preview)

Scaffold the task and independently check the bundled seed offline:

```sh
libreevolve init --problem graph_crossing_number ./drawing-task
libreevolve benchmark verify graph_crossing_number --json
```

Edit `initial_programs/seed.py` in the scaffold. To verify that file rather
than the bundled seed, pass `--candidate ./drawing-task/initial_programs/seed.py`
to `benchmark verify`. These local subprocesses are not a security sandbox.

`solve(name)` returns one pair of plain integers per vertex, in index order,
with both coordinates in [-1,000,000, 1,000,000]. The validator supplies all
edges. The four cases are public:

- `K5,5` and `K6,6` have parts 0 through n-1 and n through 2n-1. The seed
  splits each part between opposite rays of one axis. This reaches the
  Zarankiewicz construction counts of 16 and 36 respectively.
- `Q3` and `Q4` have one vertex per d-bit integer in ascending order. An edge
  flips exactly one bit. The seed draws Q3 as nested squares and joins two
  displaced copies for Q4. Try reducing the crossings between those copies.

A coincident vertex, an overlapping segment or a vertex inside another edge
invalidates the submission. Shared endpoints never count. Each pair crossing
in the interior counts once, including pairs at a common intersection. The
integer orientation tests use no tolerance. The primary score is
`1 / (1 + total crossings)` across all four drawings. Verification requires
four valid drawings with a positive score, not attainment of the bipartite
targets. `bipartite_targets_met` counts the targets met or beaten.

The separate `count_layered_crossings` utility counts inversions between
adjacent ordered layers; it is not the score here. The straight-line utility
also accepts `Fraction` coordinates, while the task uses bounded integers for
JSON replay. A drawing witnesses an upper bound, not a proof of a minimum or
of the general crossing-number conjecture. There is no held-out evaluation.
