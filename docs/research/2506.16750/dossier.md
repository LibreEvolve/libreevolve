# Autoconvolution inequality: factual dossier

This record describes the authors' reported work in [the version 2 paper](https://arxiv.org/abs/2506.16750v2); it is not a reproduction.

## Problem and reported result

The authors study the supremum of a ratio involving the squared L2 norm of a nonnegative function's autoconvolution and the product of its L-infinity and L1 norms (p. 1, equation 1). Their Theorem 1 reports a lower bound of 0.901564, using a step function with 575 equal-width intervals (pp. 1–2). They contrast this with an earlier 50-interval AlphaEvolve example whose reported bound is 0.8962 (pp. 1–2). These are source-reported results, not claims of independent verification here.

## Method and source map

- Section 2, pp. 2–3, describes translation and dilation invariance and a discrete formulation for step functions. Equations 2–3 relate the step heights to the ratio.
- Section 3, pp. 3–5, compares the authors' example with two earlier examples using plots of functions and their autoconvolutions. The ratio order in the first comparison sentence on p. 4 conflicts with the definitions and the values on p. 3; consult the source before assigning those values to examples.
- Section 4, pp. 5–6, describes a search using simulated annealing and gradient-based refinement. The abstract states that the authors' method did not use large language models. This does not establish anything about unpublished systems or independent implementations.
- Appendix A, pp. 6–8, supplies a verification listing and coefficient table; the paper also links an author repository on p. 2. The listing, table and repository content are not reproduced here, and their reuse rights have not been established.

## Boundaries

The PDF identity was checked against the manifest in [the source record](source.md). This dossier does not independently verify the theorem, comparison values, search, or experiments, and does not claim an AlphaEvolve reproduction. It does not execute the authors' code or notebook. Any future implementation should establish applicable reuse rights and separately test its numerical assumptions, coefficient ordering and baselines before asserting scientific reproduction.
