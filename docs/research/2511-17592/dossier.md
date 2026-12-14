# GigaEvo: methods and evidence dossier

This is an independently written audit of [GigaEvo v1](https://arxiv.org/html/2511.17592v1), accompanying the unchanged [source identity record](source.md). All results below are the authors' reports, not independent reproduction. The pinned PDF's identity, authors, date, DOI and paper license are recorded there. The paper is CC BY 4.0; this dossier paraphrases it and links to the source rather than redistributing figures, code or prompts. The paper license does not establish rights to external datasets, model weights, repositories, or third-party material. Check each separately before reuse.

## Source inventory

| Location | Contents and scope |
| --- | --- |
| [Abstract and §1](https://arxiv.org/html/2511.17592v1#S1) | Motivation, AlphaEvolve relationship and claimed contribution. |
| [§2](https://arxiv.org/html/2511.17592v1#S2), [Figure 1](https://arxiv.org/html/2511.17592v1#S2.F1) | Storage, DAG, evolution, mutation, configuration and problem interface; architecture diagram. |
| [§3](https://arxiv.org/html/2511.17592v1#S3), [Figure 2](https://arxiv.org/html/2511.17592v1#S3.F2) | Insight, lineage and mutation context; pipeline illustration. |
| [§4.1](https://arxiv.org/html/2511.17592v1#S4.SS1), [Figures 3–4](https://arxiv.org/html/2511.17592v1#S4.F3) | Heilbronn and circle-packing formulations and reported results; the [second figure](https://arxiv.org/html/2511.17592v1#S4.F4) illustrates 26 circles. |
| [§4.2](https://arxiv.org/html/2511.17592v1#S4.SS2), [§4.3](https://arxiv.org/html/2511.17592v1#S4.SS3), [§4.4](https://arxiv.org/html/2511.17592v1#S4.SS4) | Kissing numbers, online bin packing, and prompt/agent evolution. |
| [§5](https://arxiv.org/html/2511.17592v1#S5), [references](https://arxiv.org/html/2511.17592v1#bib) | Conclusions, limitations and cited work. |
| [Appendix A](https://arxiv.org/html/2511.17592v1#A1) | [A.1](https://arxiv.org/html/2511.17592v1#A1.SS1) task description; [A.2](https://arxiv.org/html/2511.17592v1#A1.SS2) gives an excerpt of a 443-line evolved program and omits optimization steps. |
| [Appendix B](https://arxiv.org/html/2511.17592v1#A2) | [B.1](https://arxiv.org/html/2511.17592v1#A2.SS1) final prompt; [B.2](https://arxiv.org/html/2511.17592v1#A2.SS2) agent, with its primary prompt replaced by a placeholder. |

The v1 HTML has four numbered figures and no numbered tables. Appendix code and prompts are identified but not copied or executed; external cited papers, datasets, models and repositories are not audited as part of this source inventory.

## Method and assumptions

[§2](https://arxiv.org/html/2511.17592v1#S2) describes programs with identifiers, code, lifecycle, metrics and ancestry in Redis, with optimistic concurrency. An asyncio DAG can process programs and independent stages concurrently, distinguishing data dependencies from ordering constraints. A MAP-Elites archive places programs in discretized fitness/validity cells, replacing an occupant only with a better candidate; fitness-proportional sampling chooses elites. Multiple islands and migration are supported, but [§4](https://arxiv.org/html/2511.17592v1#S4) says the reported experiments use one island because preliminary multi-island runs showed no apparent benefit. That observation is not evidence of equivalence in all settings.

The mutation agent assembles task, parent code, metrics, insights and lineage; it supports full rewrites and diffs, plus model routing. Hydra composes problem, algorithm, model, DAG and execution configuration. Problem directories specify task text, metric schema, validator and seeds. Validators return metrics including validity; exceptions can feed insight generation. [§3](https://arxiv.org/html/2511.17592v1#S3) describes model-generated individual insights, parent-to-child analyses, selected ancestors and descendants, and context assembly. Those analyses are model-generated hypotheses, not verified causal explanations.

## Author-reported evaluation

| Source | Setup and reported outcome |
| --- | --- |
| [§4.1 and Fig. 3](https://arxiv.org/html/2511.17592v1#S4.F3) | Eleven points in a unit-area equilateral triangle; maximize minimum triangle area. GigaEvo reports 0.0364 versus AlphaEvolve's 0.0365, with a visually similar configuration. The paper discusses further tuning as a possibility, not a demonstrated result. |
| [§4.1 and Fig. 4](https://arxiv.org/html/2511.17592v1#S4.F4) | Variable-radius disks in a unit square: reported sums 2.63598 for 26 (comparison 2.635) and 2.939 for 32 (previous 2.937). The figure rounds the first to 2.636. |
| [§4.2](https://arxiv.org/html/2511.17592v1#S4.SS2) | Dimension-12 kissing construction uses exact integer norm and separation checks. Qwen reportedly plateaued around 500; Gemini 2.5 Flash reached the known 840 lower bound but did not exceed it. Pretraining contamination is the authors' speculation. |
| [§4.3](https://arxiv.org/html/2511.17592v1#S4.SS3) | Online bin packing compares excess bins against offline optimum. The paper reports about 200 calls, Llama 3 7B/70B configurations and temperature 0.6; uniform matched FunSearch, Weibull excess fell from 0.68% to 0.55% in its comparison. |
| [§4.4](https://arxiv.org/html/2511.17592v1#S4.SS4) | Jigsaw rule classification: 2,048 training examples, roughly 20 times more test examples, four unseen test rules; per-rule AUC averaged across test rules. Baseline train/test 0.673/0.670, evolved prompt 0.794/0.783, agent 0.811/0.803. After about 60 generations, the reported agent used one classification-model call plus precomputed embedding similarities. |

The general backbone is Qwen3-235B-A22B-Thinking-2507 with defaults, with task-specific exceptions above; prompt evolution uses Qwen2.5-14B-Instruct for classification and gpt-oss-120b for evolution. See [§4](https://arxiv.org/html/2511.17592v1#S4) and [§4.4](https://arxiv.org/html/2511.17592v1#S4.SS4). Results, metrics and baselines are as reported, not independently verified.

## Relationships, gaps and proposed checks

The paper positions the design as an alternative implementation inspired by AlphaEvolve, compares packing to FunSearch, and cites mathematical exploration work; its comparisons are author claims, not proof of identical implementations. Its [abstract](https://arxiv.org/abs/2511.17592v1) and introduction name different GitHub organization URLs. Resolve repository identity, revision and code license before relying on either. The source record does not pin an implementation revision. The paper references [AlphaEvolve](https://arxiv.org/html/2511.17592v1#bib.bib4) and [FunSearch](https://doi.org/10.1038/s41586-023-06924-6); their full methods and comparator protocols were not independently reconciled here. The public LibreEvolve [ProgramDatabase](../../../libreevolve/core/database.py) explicitly distinguishes its MAP-Elites archive from the GigaEvo lifecycle database; the [evaluator](../../../libreevolve/core/evaluator.py) and [archive tests](../../../tests/population/test_database.py) are implementation references, not evidence of parity. A full behavior-by-behavior comparison remains open.

Primary-source comparison: [AlphaEvolve](https://arxiv.org/pdf/2506.13131v1), Appendix B.12 and Fig. 14, reports the unit-square 26-circle result as 2.635 and the 32-circle result as 2.937; its Heilbronn Fig. 13 reports at least 0.0365 in a unit-area triangle. These are the rounded baselines GigaEvo cites, rather than proof that the runs used identical settings or tolerances. [FunSearch](https://pmc.ncbi.nlm.nih.gov/articles/PMC10794145/) Table 1 reports 0.68% for Weibull 5k, but also 0.32% and 0.03% for 10k and 100k; GigaEvo's summary does not identify the instance size behind its 0.55% comparison. Its comparator protocol and denominator remain unresolved, so a matched improvement cannot be independently established from these summaries.

The paper does not specify enough here to reconstruct every run: capture code and dependency revisions, exact model endpoints and versions, seeds, complete configurations and prompts, dataset splits and permissions, machine and budget details, stopping rules, independent repetitions and uncertainty. Clarify the bin-packing percentage denominator, comparator protocol, and the stated Llama 3 model sizes from original artifacts. Obtain exact geometric coordinates and numerical tolerances for independent feasibility checks. Assess training/test leakage and any selection on test data before interpreting classification results. The paper's [§5](https://arxiv.org/html/2511.17592v1#S5) itself limits current scope to single-file Python and calls for further multi-island investigation.

Proposed offline engineering tests: verify archive replacement and ties on small fixtures; check DAG ordering and failure propagation; validate generated geometric certificates using independently implemented constraints; check AUC aggregation and dataset separation on synthetic examples. These would test interfaces or certificates only, not reproduce the paper's experiments. No benchmark, model, provider workload or scientific reproduction was run for this dossier.

The verification command in the existing source record contains an extra backslash in its printf format. To verify the same unchanged digest and bytes, use `sha256sum /path/to/2511.17592v1.pdf` and compare its output to the digest in [source.md](source.md).
