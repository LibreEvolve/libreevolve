# EvoRubric: public source and evidence dossier

Xin Guan and colleagues, *EvoRubric: Self-Evolving Rubric-Driven RL for Open-Ended Generation*, [arXiv:2605.29847](https://arxiv.org/abs/2605.29847), [DOI 10.48550/arXiv.2605.29847](https://doi.org/10.48550/arXiv.2605.29847). Version 1 was submitted 28 May 2026; version 2 was submitted 8 October 2026. This dossier describes [v2](https://arxiv.org/html/2605.29847v2), not v1. The source identifies the [arXiv perpetual non-exclusive distribution license](https://arxiv.org/licenses/nonexclusive-distrib/1.0/); it does not grant a general license to redistribute the paper or third-party artifacts. This independently written summary includes neither the paper nor its figures, tables, prompts, data, or code.

The downloaded [v1 PDF](https://arxiv.org/pdf/2605.29847v1) was 1,089,746 bytes, SHA-256 `3579085619610d97a03019d495a584c6dfce76f4ea951dda3103f02395bec1d5`. The downloaded [v2 PDF](https://arxiv.org/pdf/2605.29847v2) was 754,191 bytes, SHA-256 `e255f4e9191786340db819f53d360c8ad8678ea30097843e73f787f47b6a7ed3`. The manifest alongside this file checks this dossier, not the remote PDFs. Hashes identify bytes; they do not establish rights or scientific correctness.

## Source map

| Location | Contents |
| --- | --- |
| [§1–2](https://arxiv.org/html/2605.29847v2#S1) | Motivation and related approaches. |
| [§3](https://arxiv.org/html/2605.29847v2#S3) | Shared-policy roles, verification signals, rewards and memory. |
| [§4](https://arxiv.org/html/2605.29847v2#S4) | Setup, results, ablations and human evaluation. |
| [§5 and appendices](https://arxiv.org/html/2605.29847v2#S5) | Conclusions and further method, evaluation and prompt details. |

## Method and reported findings

The authors describe training a single policy to produce both responses and evaluation criteria. A frozen initial-policy copy checks proposed criteria, while a separate frozen grader scores responses. Feedback combines criterion validity, discrimination among responses, agreement between candidate rubric sets, and a per-query memory of selected criteria. The roles receive different rewards and share a policy update ([§3](https://arxiv.org/html/2605.29847v2#S3)). These are descriptions of the paper, not verified properties of an implementation.

The authors report experiments with Qwen3 8B and 14B policies trained separately in medical, writing and science domains, evaluated across five benchmarks against matched static and externally evolving rubric baselines. The evaluation uses a different model family as judge, with human audits as additional evidence ([§4.1](https://arxiv.org/html/2605.29847v2#S4.SS1), [§4.5](https://arxiv.org/html/2605.29847v2#S4.SS5)). Across three training seeds, the authors report five-benchmark macro-averages of 56.28 and 61.13, respectively, with gains of 3.09 and 2.06 points over their strongest matched baselines ([Table 1 and §4.2](https://arxiv.org/html/2605.29847v2#S4.SS2)). These results depend on the selected data, baselines and evaluation protocol; they do not establish general superiority.

## Evidence boundary

The two downloaded PDF hashes were measured locally. No training, model or provider calls, benchmark runs, or scientific reproduction were performed. The numerical results and method claims above are author-reported; independent reproducibility, artifact availability, and generalization remain unknown. The source map is a guide, not an exhaustive audit of all figures, tables, equations, appendices or claims. The paper does not establish equivalence to LibreEvolve or AlphaEvolve.
