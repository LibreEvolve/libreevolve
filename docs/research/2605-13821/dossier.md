# AEvo: source and evidence dossier

Jiayi Zhang and colleagues, *Harnessing Agentic Evolution*, [arXiv:2605.13821v1](https://arxiv.org/abs/2605.13821v1), submitted 13 May 2026, [DOI 10.48550/arXiv.2605.13821](https://doi.org/10.48550/arXiv.2605.13821). The paper is available under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written description uses the authors' terminology but does not redistribute their figures, tables, code, or paper. That license does not establish rights to third-party artifacts.

The examined v1 PDF is 1,450,611 bytes; its SHA-256 is `40b5c2cde5b1886488a67b511d7dd780756304a5714d8b3261b8fe35e47beba0`. The adjacent checksum manifest covers this dossier, not the externally hosted PDF. A checksum establishes byte identity, not correctness or permission. Source details and claims below refer to v1 and may differ in a later version.

## Source map

| Location | Scope |
| --- | --- |
| [§1–2](https://arxiv.org/html/2605.13821v1#S1) | Motivation and related work. |
| [§3](https://arxiv.org/html/2605.13821v1#S3) | Formulation of evolution rounds and accumulated context. |
| [§4](https://arxiv.org/html/2605.13821v1#S4) | Meta-editing and harness design, with procedure- and agent-based instantiations. |
| [§5](https://arxiv.org/html/2605.13821v1#S5) | Settings, results, dynamics, ablations and case study. |
| [§6](https://arxiv.org/html/2605.13821v1#S6) | Conclusions and future work. |
| [Appendices](https://arxiv.org/html/2605.13821v1#A1) | Ablation, implementation and additional experimental details. |

## Method

The authors model a search as rounds producing candidates and evaluation context, including feedback, failures, traces and costs. They distinguish a fixed procedure for continuing search from an agent that decides how to proceed from its context ([§3](https://arxiv.org/html/2605.13821v1#S3)). AEvo adds a meta-agent that edits the mechanism or context guiding a subsequent segment of evolution, and a harness that records the segment's evidence. The paper describes the evaluator as isolated from those agents ([§4](https://arxiv.org/html/2605.13821v1#S4)). These are the authors' design claims; this dossier does not verify an implementation's isolation properties.

## Evaluation and limits

The paper reports evaluations on Terminal-Bench, ARC-AGI-2 and three open-ended optimization tasks against procedure- and agent-based baselines. Its settings distinguish average-over-three results on the first two benchmarks from best-of-three results on the open-ended tasks, alongside iteration and cost measures ([§5.1](https://arxiv.org/html/2605.13821v1#S5.SS1)). The authors report improvements over their selected baselines ([§5.2](https://arxiv.org/html/2605.13821v1#S5.SS2)); these are author-reported results under their chosen settings, not independent verification or proof of general superiority.

No model calls, generated code, benchmark runs, or scientific reproduction were performed for this dossier. The source map is a guide, not a complete claim inventory or audit of every figure and table. Independent reproduction would require separately assessing availability, rights, evaluation conditions, versions, costs and uncertainty. The paper does not establish that AEvo is equivalent to LibreEvolve or to another research system.
