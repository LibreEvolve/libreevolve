# CPU matrix multiplication tiling

This benchmark evolves a small CPU matmul schedule. A candidate defines
`choose_plan(m, n, k)` and returns `(tm, tn, tk, rm, rn, order)`. The three
tile extents and the two register block extents must be integers in `[1, 64]`,
with `rm <= tm` and `rn <= tn`. `order` is a permutation of `"mnk"` and gives
the outer-to-inner order of the tiled row, column, and reduction loops.

The trusted validator runs the selected plan on several fixed matrix shapes,
including dimensions that do not divide evenly by the selected tiles. Every
edge tile is clipped to its true extent. It checks that the result has exactly
`m` rows and `n` columns, contains finite values, and agrees with an
independent CPU reference within absolute and relative tolerance `1e-5`.
Invalid plans and incorrect products do not receive a score. Candidate code
selects the plan; trusted code performs the multiplication and computes its
cost.

## Analytical traffic model

The model counts binary64 elements and reports bytes using eight bytes per
element. It does not measure elapsed time or claim to model cache hardware.
For each loop, the actual extent of a tile is the remaining dimension clipped
to its tile size, so remainder tiles contribute only their real elements.

HBM traffic counts operand transfers and output partials implied by the loop
order. An A tile can be reused across column tiles when the `n` loop is inside
the `k` loop; otherwise it is loaded for each relevant `(i, j, p)` tile. A B
tile can be reused across row tiles when `m` is inside `k`; otherwise its
transfer repeats for each relevant `(i, j, p)` tile. Each operand transfer is
counted using the clipped row, column, and reduction extents. If `k` is the
innermost loop, each completed output tile is written once. If `k` is outside
another loop, output partials are written after each reduction tile, and each
partial after the first also reads the prior output tile from HBM.

SRAM traffic counts the actual A tile elements once per `rn` register
sub-block and the actual B tile elements once per `rm` register sub-block for
each multiply step, plus two accesses per output element per reduction tile
for accumulator read and write. Register blocking therefore changes the
modeled SRAM input reuse. `sram_bytes` and `hbm_bytes` are the corresponding
element totals multiplied by eight. The reported component counts make these
calculations inspectable. For each scored shape, efficiency is the ideal HBM bytes
`8 * (m*k + k*n + m*n)` divided by the sum of modeled HBM and SRAM
bytes; the final score is the arithmetic mean across shapes. This deterministic model is intended for comparing
schedules under a shared analytical assumption; it does not include cache
replacement, prefetching, instruction overhead, or device timing.

The benchmark is CPU-only and offline. It has no attention workload, accelerator
imports, optional GPU timing lane, or real timing score.
