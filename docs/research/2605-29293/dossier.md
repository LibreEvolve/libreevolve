# LLM-ALSO: public-source research dossier

Xiaoguang Wu, Zhi Zheng and Hui Xiong, *LLM-ALSO: LLM-Driven Adaptive Learning-Signal Optimization for Multi-Agent Reinforcement Learning*, [arXiv:2605.29293v1](https://arxiv.org/abs/2605.29293v1), submitted 28 May 2026, [DOI 10.48550/arXiv.2605.29293](https://doi.org/10.48550/arXiv.2605.29293). The examined [v1 PDF](https://arxiv.org/pdf/2605.29293v1) has 712,323 bytes and SHA-256 `06b9bcb459f40437119f2c95153985a0e8682e0509ca12be9bd5f32147c888f5`. The digest identifies the retrieved bytes, not their correctness or permission to reuse them.

The [arXiv record](https://arxiv.org/abs/2605.29293v1) links to the [arXiv perpetual non-exclusive distribution license](https://arxiv.org/licenses/nonexclusive-distrib/1.0/license.html). That grant is to arXiv and does not establish a general license for republication. This original factual summary does not redistribute the paper, figures, tables, data or code. The adjacent manifest covers this dossier, not the external PDF.

## Source map

| Location | Subject |
| --- | --- |
| [§1–2](https://arxiv.org/html/2605.29293v1#S1) | Motivation and related work. |
| [§3](https://arxiv.org/html/2605.29293v1#S3) | Problem, shaping configuration, model roles and validation. |
| [§4](https://arxiv.org/html/2605.29293v1#S4) | Experimental setup, main results, adaptation and ablation. |
| [§5 and limitations](https://arxiv.org/html/2605.29293v1#S5) | Conclusions and limits. |
| [Appendices A–D](https://arxiv.org/html/2605.29293v1#A1) | Budget accounting, configuration details, adaptation analysis and learner parameters. |

## Method and evidence

The authors describe a cooperative multi-agent reinforcement learning method in which one language-model role diagnoses training behavior and another proposes structured reward-shaping configurations. Candidate changes are evaluated on short branches from checkpoints against a no-change alternative before a branch can be promoted. Evaluation uses the original sparse task reward rather than the auxiliary shaping signal ([§3](https://arxiv.org/html/2605.29293v1#S3), [§4.1](https://arxiv.org/html/2605.29293v1#S4.SS1)). These are descriptions of the paper, not verification of a running system.

The authors report experiments across five Level-Based Foraging configurations using QMIX and MAPPO, compared with sparse training, fixed shaping and a single-model fixed configuration. Table 1 reports mean and standard deviation of maximum and average sparse return across seeds. LLM-ALSO has the highest printed average in nine of ten learner–configuration combinations; in the other, fixed shaping has the higher printed mean. Several maximum-return values are tied after rounding. These are comparisons of reported point estimates, not significance tests or evidence of universal improvement ([§4.1–4.2, Table 1](https://arxiv.org/html/2605.29293v1#S4.SS2)).

For one representative QMIX setting, the authors report a promoted change at the first checkpoint and retention of the no-change branch at the second. Their single-versus-dual-model ablation concerns that representative setting and supports a limited comparison, not a general causal conclusion ([§4.3–4.4, Figures 4–6 and Table 2](https://arxiv.org/html/2605.29293v1#S4.SS3)). The paper itself limits its experiments to one benchmark family and notes the extra branch-training cost and the imperfect relationship between short and long-term outcomes ([limitations](https://arxiv.org/html/2605.29293v1#S5)).

## Verification boundary

**Reproduced:** retrieval and SHA-256 byte identity of the public v1 PDF. **Author-reported:** the method, experimental measurements and checkpoint outcomes above. **Unknown:** independent scientific reproducibility, generalization beyond the reported settings, rights to redistribute third-party material, and how the method would perform in this project. No model calls, training, benchmark runs, generated-code tasks or scientific reproduction were performed. The map is a guide to the paper, not an exhaustive audit of every claim or artifact.
