# Ramsey numbers: source and reproduction dossier

## Source identity and evidence

Ansh Nagda, Prabhakar Raghavan and Abhradeep Thakurta, *Reinforced Generation of Combinatorial Structures: Ramsey Numbers*, [arXiv:2603.09172v5](https://arxiv.org/abs/2603.09172v5), 21 April 2026, [DOI](https://doi.org/10.48550/arXiv.2603.09172). The [versioned HTML](https://arxiv.org/html/2603.09172v5) identifies CC BY 4.0. This dossier is an original summary; it distributes no paper, code, graph, or other artifact. Section and table references below are to v5, not a promise about later revisions.

The paper's §1.1 links public [witness constructions](https://github.com/google-research/google-research/tree/master/ramsey_number_bounds/improved_bounds) and [generated search algorithms](https://github.com/google-research/google-research/tree/master/ramsey_number_bounds/code). These are separate evidence from the article; their contents, license, revision and correspondence to a particular run must be checked before reuse or execution. The article itself is a report of results, not an independent verification performed by this project. HTML rendering omits or mangles some appendix algorithm references; consult the versioned PDF from arXiv for those details.

## Problem and reported results

In §1, R(r,s) is the least order at which every undirected graph contains an r-clique or an s-vertex independent set. A graph on n vertices avoiding both certifies only the lower bound R(r,s) ≥ n+1; an upper bound requires a different argument. The abstract and §1.1 report nine improved lower bounds: R(3,13) ≥ 61, R(3,18) ≥ 100, R(4,13) ≥ 139, R(4,14) ≥ 148, R(4,15) ≥ 159, R(4,16) ≥ 174, R(4,18) ≥ 209, R(4,19) ≥ 219 and R(4,20) ≥ 237. These are author-reported bounds relative to the cited prior results, not exact Ramsey numbers. Table 1 also reports matches for other cells, including known exact values; its per-cell status and scope matter. The §1.1 prose omits the new value for R(4,15), which is explicit in the abstract and Table 1.

## Method and evaluation

Section 2, Algorithm 1 describes a population of programs initialized by an empty-graph baseline. A performance-based selector chooses a parent for LLM mutation; each generated program returns a primary graph and a larger prospect. An invalid primary graph gets −1. A valid primary graph scores its vertex count multiplied by 4 above, 2 at, or 1 below the current best graph size. If the prospect is larger, a bonus up to 0.5 rewards fewer forbidden structures relative to the expected count in an edge-probability-0.5 random graph. Thus the prospect bonus is a search signal, not a certificate. The population is augmented until the compute budget ends; the best-scoring program is returned. Verify any final witness independently by enumerating both forbidden structures.

Section 2 and Table 2 classify generated searches by initialization: random/stochastic, algebraic, cyclic/circulant, and hybrid/fractal/spectral. The authors say cell-specific searches did not transfer well, that clique counting was not limiting for their instances, and that Gemini 3 summaries of generated code were scrutinized by the authors. Section 3 compares selected publicly documented computational baselines; it does not establish superiority against every possible method or equal-compute baseline. Section 4 attributes human effort to designing the overarching search procedure.

## Relationship to AlphaEvolve and this repository

The original [AlphaEvolve paper, Novikov et al., arXiv:2506.13131v1](https://arxiv.org/html/2506.13131v1) (§§2.1–2.5) describes task-specified evaluation, prompt sampling, code mutations, scoring and an evolving program database. Its HTML states CC BY-NC-ND 4.0; this dossier links and summarizes rather than copying its material. Ramsey's Algorithm 1 specializes that general pattern with graph validity and a prospect score.

LibreEvolve's [loop](../../../libreevolve/core/loop.py), [evaluator](../../../libreevolve/core/evaluator.py), and [island archive](../../../libreevolve/population/islands.py) are analogous engineering components, not evidence of identical selection, scoring, model, infrastructure or results. The maintained [preview documentation](../../README.md) scopes the supported product to bounded Python bin packing. It does not provide the Ramsey task, witness verifier, or a reproduction of the paper. Implementing a graph evaluator and search adapter would require separate work and validation.

## Reproducibility gaps and next checks

- Pin and inventory the public code and graph revisions, licenses, dependencies, per-cell outputs and hashes; map each witness to its claimed bound. This dossier has not audited or executed them.
- Independently parse each witness and check graph order, symmetry, absence of loops, and exhaustive absence of r-cliques and s-independent sets. Record verifier version, input digest and output; compare against an independently implemented checker. A successful witness check establishes a lower bound, not a replay of discovery.
- Recover per-cell prompts, model versions, sampling and selection parameters, random seeds, evaluation budgets, timeouts, hardware, complete run histories and failure handling. Algorithm 1 specifies a compute-budget loop but does not by itself give all such run-level settings. Inspect the released material before concluding a detail is unavailable.
- Re-run with a documented environment and multiple seeds, report failed runs and compute costs, and distinguish algorithm discovery from execution of a released algorithm. No scientific reproduction, benchmark, or provider call is claimed here.
