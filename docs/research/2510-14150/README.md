# CodeEvolve v4: source and research notes

Henrique Assumpção, Diego Ferreira, Leandro Campos and Fabricio Murai, *CodeEvolve: an open source evolutionary coding agent for algorithmic discovery and optimization*, [arXiv:2510.14150v4](https://arxiv.org/abs/2510.14150v4), revised 12 March 2026, [DOI 10.48550/arXiv.2510.14150](https://doi.org/10.48550/arXiv.2510.14150). The versioned HTML displays a slightly different title. The record describes 21 pages, 16 figures and 8 tables; later revisions exist and are not assessed here.

The versioned [PDF](https://arxiv.org/pdf/2510.14150v4) retrieved for this audit was 2,094,810 bytes and its SHA-256 was `8dc8c35d24e2f6bce81e9608609e10b4dac5dd7072d155d9cd5c575d47472405`. To check a separately obtained PDF, use `sha256sum 2510.14150v4.pdf` and compare it with [SHA256SUMS](SHA256SUMS). A hash identifies these bytes; it does not establish scientific correctness.

The [versioned HTML](https://arxiv.org/html/2510.14150v4) identifies its license as arXiv's perpetual non-exclusive license. This note independently describes the source and links to it; it does not redistribute paper text, figures, prompts, code or data. That license does not establish rights to third-party datasets, models, code or other materials. The paper links its [authors' implementation](https://github.com/inter-co/science-codeevolve); its revision, dependencies and reuse rights have not been audited here.

## Source map

- [Sections 1–3](https://arxiv.org/html/2510.14150v4#S1) introduce the problem, related work and preliminaries.
- [Section 4](https://arxiv.org/html/2510.14150v4#S4) describes model selection, evolutionary operators, scheduling and population management.
- [Section 5](https://arxiv.org/html/2510.14150v4#S5) reports benchmark setup, results and ablations; [section 6](https://arxiv.org/html/2510.14150v4#S6) concludes.
- [Appendices A–D](https://arxiv.org/html/2510.14150v4#A1) cover benchmark definitions, supplementary results, configuration guidance, and examples. The latter examples are neither copied nor executed here.

## Methods and reported results

The authors describe an island-based evolutionary search using language models to propose candidate programs, with task-specific evaluation feeding selection. Their design includes recombination, adaptive meta-prompting, refinement, scheduling and a quality-diversity archive ([§4](https://arxiv.org/html/2510.14150v4#S4)). These are descriptions of the paper's proposed system, not evidence that LibreEvolve implements the same behavior.

The authors report comparisons on mathematical and heuristic-design benchmarks and investigate component ablations ([§5](https://arxiv.org/html/2510.14150v4#S5), [Appendix B](https://arxiv.org/html/2510.14150v4#A2)). Their reported performance and cost comparisons are source claims. Differences in models, budgets, evaluation protocols and revisions can affect interpretation; the present note has not independently reconciled those comparisons with original baselines or run data.

## Boundaries and open work

This source map is a starting point, not the complete claim-by-claim inventory. Equations, every table and figure, detailed configurations, discrepancies, and cross-paper dependencies remain to be checked against the pinned edition. Resolve release revisions, seeds, budgets, logs, evaluation procedures and permissions before attempting any independent comparison. No models, generated code or benchmarks were executed; no scientific result is independently reproduced by this document.
