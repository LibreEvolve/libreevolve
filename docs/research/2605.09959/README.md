# G-Zero: public source record

Chengsong Huang and coauthors, *G-Zero: Self-Play for Open-Ended Generation from Zero Data*, [arXiv:2605.09959v1](https://arxiv.org/abs/2605.09959v1), submitted 11 May 2026, DOI [10.48550/arXiv.2605.09959](https://doi.org/10.48550/arXiv.2605.09959). The [versioned HTML](https://arxiv.org/html/2605.09959v1) identifies the paper as CC BY 4.0. This record is independently written and attributes findings to the paper; neither the paper nor its code or data is redistributed here. Rights to separately linked artifacts have not been assessed.

The [versioned PDF](https://arxiv.org/pdf/2605.09959v1) was retrieved independently and measured at 1,980,993 bytes. `SHA256SUMS` records its full digest using the local filename `2605.09959v1.pdf`. For a local copy in this directory, run `sha256sum -c SHA256SUMS`. Matching bytes do not independently establish scientific correctness or license status.

## Method described by the authors

The paper describes a proposer and a generator that co-evolve, using a hint-conditioned change in the generator's probability of its unassisted response as an internal signal. It reports GRPO for the proposer and DPO for the generator, with filtering of candidate preference pairs. See [section 3](https://arxiv.org/html/2605.09959v1#S3), especially [sections 3.1–3.3](https://arxiv.org/html/2605.09959v1#S3.SS1). This summary is descriptive; no training, generated-code task, model call, or autonomous workflow was run for this record.

The authors present a best-iterate guarantee for an idealized standard-DPO setting, conditional on assumptions including adequate exploration and controlled pseudo-label score noise. This is not a general proof that the practical system improves on every task. See [section 3.4](https://arxiv.org/html/2605.09959v1#S3.SS4) and [appendix D](https://arxiv.org/html/2605.09959v1#A4).

## Evaluation and evidence status

The authors report testing Qwen3-8B-Base and Llama-3.1-8B-Instruct on AIME, IFEval and AlpacaEval 2.0. Although training is described as verifier-free, their AlpacaEval assessment uses a model judge; that evaluation should not be described as judge-free. See [section 4.1](https://arxiv.org/html/2605.09959v1#S4.SS1).

In [table 1 and section 4.2](https://arxiv.org/html/2605.09959v1#S4.SS2), the authors report that the seven-metric average rose from 33.95 to 35.43 for Qwen and from 42.77 to 43.90 for Llama after two rounds. The table also reports Qwen's AlpacaEval length-controlled score falling from 8.94 to 8.47, so the aggregate gain does not mean every metric improved. These are author-reported results, not independent replication or a claim about other models or tasks.

The authors discuss filtering, shifting distributions and later-round behavior in [section 5](https://arxiv.org/html/2605.09959v1#S5), and limitations in [appendix E](https://arxiv.org/html/2605.09959v1#A5). The checksum was independently checked against a fresh public download. The experiments, statistical significance, theorem proof, external artifacts and reproducibility of reported gains remain unverified here. No benchmark, training or scientific reproduction was performed.
