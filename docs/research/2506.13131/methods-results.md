# AlphaEvolve v1: methods and reported results

This is a selective, independently written reading of [Novikov et al., arXiv:2506.13131v1](https://arxiv.org/html/2506.13131v1), complementing [the source identity and rights record](source.md). The paper's versioned record states CC BY-NC-ND 4.0; this document describes facts and does not reproduce the paper, code, figures or tables. Claims below are **author-reported**, not independently reproduced. This is not a complete dossier or an audit of all source elements.

## Method

- [§2.1](https://arxiv.org/html/2506.13131v1#S2.SS1): a user supplies a machine-gradeable evaluator returning scalar metrics and an initial program with marked regions eligible for change. The evaluator may be a simple check or a much more expensive computation. An evaluator's validity is therefore a premise of the search, not established by a high score alone.
- [§§2.2–2.3](https://arxiv.org/html/2506.13131v1#S2.SS2): prompts can include previously scored programs and task context; an optional separate process evolves prompt instructions. The paper describes an ensemble of Gemini 2.0 Flash and Pro, and structured edit blocks or full-block output.
- [§§2.4–2.6](https://arxiv.org/html/2506.13131v1#S2.SS4): candidates are evaluated, optionally in stages or in parallel, and stored with results. The database design draws on MAP-Elites and island populations. An asynchronous controller coordinates model sampling and evaluation nodes to increase throughput. Multiple metrics and optional model-generated feedback are supported.

## Evaluation and limits

- [§3.1 and Appendix A](https://arxiv.org/html/2506.13131v1#S3.SS1) report matrix multiplication constructions, including the 48-scalar-multiplication complex 4-by-4 result already identified in the source record. The construction is an upper bound, not proof of optimality. No witness was checked here.
- [§3.2 and Appendix B](https://arxiv.org/html/2506.13131v1#S3.SS2) report tests on a curated collection of over 50 mathematical problems. The authors state that the best known construction was rediscovered in 75% of cases and improved in 20%; these are the authors' case-based figures, not independent estimates of general performance. They describe evolving search heuristics with a fixed per-run time budget and passing forward the best construction. Appendix B supplies individual problem details and should be consulted before interpreting a particular result.
- [§3.3.1](https://arxiv.org/html/2506.13131v1#S3.SS3.SSS1) describes scheduling evaluation using historical workload/capacity snapshots, an unseen test set and subsequent deployment. The authors report average recovery of 0.7% of fleet-wide compute resources after deployment. Neither the workloads nor this operational result were independently verified here; the figure is specific to their environment.
- [§4 and Figure 8](https://arxiv.org/html/2506.13131v1#S4) compare variants without evolution, explicit context, meta-prompt evolution, full-file evolution, or the larger model on specified tasks. The figure reports averages across targets and three independent runs with different seeds. These experiments support the authors' interpretation for their chosen settings; they do not establish each component's effect on every task.
- [§6](https://arxiv.org/html/2506.13131v1#S6) identifies the need for an automated evaluator as a principal limitation. Evaluator design, compute budgets, model access, task-specific inputs and randomness matter for reproduction. This reading does not establish that all such inputs are publicly available.

For a separate bounded account of the kernel tiling case, see [§3.3.2](kernel-tiling.md).

## Local comparison and remaining work

The public repository's [`libreevolve/alpha.py`](../../../libreevolve/alpha.py) describes a bounded local onboarding workflow; its name alone does not establish identity or parity with the paper's system. A full implementation and test reconciliation, inventory of figures, tables, equations and references, checking external artifacts and their rights, and independent scientific reproduction remain open. This record does not import external artifacts or execute generated code, models, providers, or benchmarks. An unresolved question is which task-specific inputs and evaluator implementations are available under suitable rights for a future reproduction.
