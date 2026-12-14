# Pallas shape and correctness: source boundaries

This independently written source account supplements the [kernel tiling case](kernel-tiling.md). It describes possible test-design concerns; it is not a benchmark, an implementation, or a reproduction of the paper's results. The AlphaEvolve paper is available under CC BY-NC-ND 4.0; no paper text, code, figure, or table is reproduced here. See the [versioned source record](source.md).

## What the sources say

- [AlphaEvolve v1 §3.3.2](https://arxiv.org/html/2506.13131v1#S3.SS3.SSS2) describes a Pallas matrix-multiplication tiling heuristic evaluated over input shapes, with shapes divided between optimization and assessment. It does not publish a complete shape corpus, test oracle, tolerances, or a runnable benchmark in that subsection. [§4](https://arxiv.org/html/2506.13131v1#S4) concerns other tasks; [appendices A and B](https://arxiv.org/html/2506.13131v1#A1) cover mathematical results rather than a Pallas test schema.
- The JAX [Grids and BlockSpecs guide](https://docs.jax.dev/en/latest/pallas/grid_blockspec.html) describes block indexing and partial blocks. For a shape not evenly divisible by a block shape, out-of-bounds input is padded with unspecified values and out-of-bounds output discarded. Supported block shapes depend on backend and dtype; consult the guide and the pinned JAX version for a real test.
- The JAX [Pallas design](https://docs.jax.dev/en/latest/pallas/design/design.html) describes an XLA-based interpretation path useful for debugging and compiler correctness comparisons. This is not evidence that an interpreted test proves hardware behavior or performance.

## A proposed two-axis test matrix

The following is a design suggestion, not a source-provided corpus or executable schema. For a two-dimensional array and a separately selected two-dimensional block shape, classify each array axis as **even** (divisible by its block dimension) or **partial** (not divisible). Record all four combinations: even/even, even/partial, partial/even, and partial/partial. Specify the operation, input and output shapes, dtype, block shape, grid and index mapping for each case. These labels alone do not establish that a configuration is supported on a particular backend.

For each supported case, compare all in-bounds output elements against an independently specified reference, with an explicit exact or tolerance-based criterion appropriate to the operation and dtype. Record the reference and inputs, tolerance, backend, hardware, and library versions. Include a deliberately perturbed in-bounds output as a negative control to show that the comparison rejects a mismatch. Do not rely on padding values, and do not treat a shape label or a passing interpreter comparison as proof of actual accelerator correctness. Matmul additionally has a contraction dimension and operand compatibility constraints; a two-axis output matrix alone does not cover those concerns.

No case data, JAX kernel, measurement, or claim of numerical or performance validation is supplied here. A future implementation needs its own supported configurations, oracle and evidence.
