# LEVI: source and evidence dossier

Temoor Tanveer, *LEVI: Stronger Search Architectures Can Substitute for Larger LLMs in Evolutionary Search*, [arXiv:2605.09764v1](https://arxiv.org/abs/2605.09764v1), submitted 10 May 2026, [DOI 10.48550/arXiv.2605.09764](https://doi.org/10.48550/arXiv.2605.09764). The paper is licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written summary does not redistribute the paper, figures, tables, or code; the paper's license does not establish rights to third-party artifacts.

The examined [v1 PDF](https://arxiv.org/pdf/2605.09764v1) is 1,568,204 bytes; its SHA-256 is `66cb851e38702e08213cc455f3c457289b2297be9b413be6372d21da5f0cfc58`. The adjacent checksum manifest covers this dossier, not the externally hosted PDF. A digest identifies bytes; it does not establish their correctness or permission. Claims below refer to v1 and are attributed to the author.

## Source map

| Location | Scope |
| --- | --- |
| [§1–2](https://arxiv.org/html/2605.09764v1#S1) | Motivation and related work. |
| [§3](https://arxiv.org/html/2605.09764v1#S3) | Archive initialization, model routing and proxy benchmark selection. |
| [§4](https://arxiv.org/html/2605.09764v1#S4) | Systems and prompt-optimization evaluations and ablations. |
| [§5](https://arxiv.org/html/2605.09764v1#S5) | Conclusions and limitations. |
| [Appendices A–J](https://arxiv.org/html/2605.09764v1#A1) | Settings, reproducibility notes, ablations, templates and example solutions. |

## Method and reported results

LEVI is presented as an evolutionary search framework that combines an archive intended to retain diverse solutions, model routing based on mutation role, and proxy evaluation intended to preserve candidate rankings ([§3](https://arxiv.org/html/2605.09764v1#S3)). The author argues that these design choices can improve search efficiency even when smaller models perform much of the work.

The paper reports systems-research and prompt-optimization comparisons, including budget and rollout savings against selected published baselines ([§4](https://arxiv.org/html/2605.09764v1#S4)). These are author-reported results under the paper's settings, not independently verified measurements or a guarantee of general superiority. The conclusion identifies limits including dependence on the chosen descriptors and proxy construction ([§5](https://arxiv.org/html/2605.09764v1#S5)).

No model calls, generated code, benchmark runs, or scientific reproduction were performed for this dossier. The source map is a guide, not a complete audit of every figure, table, or claim. This paper does not establish that LEVI is equivalent to LibreEvolve or to Google's unpublished implementation. Any future reproduction needs separate assessment of source versions, rights, evaluation conditions, costs and uncertainty.
