# Agentic Harness Engineering: source and evidence dossier

Jiahang Lin and coauthors, *Agentic Harness Engineering: Observability-Driven Automatic Evolution of Coding-Agent Harnesses*, [arXiv:2604.25850v4](https://arxiv.org/abs/2604.25850v4), 18 May 2026; [full text](https://arxiv.org/html/2604.25850v4); [DOI](https://doi.org/10.48550/arXiv.2604.25850). The versioned PDF retrieved for this record is 1,432,986 bytes, SHA-256 `299f2633b4c13db7bed52434b4db7c48ea621993581014d30e7bcd036d3464df`. The unversioned record now offers a later edition; results here refer to v4.

The source declares the [arXiv perpetual non-exclusive distribution license](https://arxiv.org/licenses/nonexclusive-distrib/1.0/). That notice is not a general license to republish the paper, code, or third-party datasets. This dossier uses independent prose and links; it does not include paper figures, prompts, code, datasets, or operational procedures. External artifact rights were not assessed.

## Evidence boundary

The digest was checked against the downloaded v4 PDF. This verifies byte identity against the recorded digest, not the accuracy of the paper. The findings below are **author-reported**, not independently reproduced. No benchmark, agent run, model call, or provider workload was performed. Availability of the exact execution environment, datasets, traces, model versions, and independent replication is unknown.

## Source map

| Location in v4 PDF | Content |
| --- | --- |
| Abstract and §1, pp. 1–3; Figure 1, p. 2 | Motivation, reported main comparison and overview. |
| §2, p. 3 | Related work; the cited external sources were not independently audited. |
| §3, pp. 3–5; Figure 2, p. 4; Algorithm 1, p. 5 | The authors' components and proposed process. The algorithm is identified but its procedure is omitted here. |
| §4, pp. 6–9; Tables 1–3, pp. 6–8; Figures 3–4, pp. 8–9 | Benchmark results, transfer, ablation and attribution analyses. |
| §5, pp. 9–10 | Conclusions and stated limitations. |
| References, pp. 10–15 | Bibliography; external references not audited. |
| Appendix A, pp. 15–17; Equations 1–2, pp. 15–16; Tables 4–5, pp. 16–17 | Experimental settings and definitions of pass rate and token efficiency. |
| Appendices B–C, pp. 17–34; Figures 5–11, pp. 27–34 | Prompts, configurations, case studies and illustrative edits. Their operational details and listings are excluded. |
| Appendices D–E, p. 35; Figures 12–13 | Per-round attribution summaries and broader impact. |

This map identifies source objects without reproducing their contents. It is not a visual or raw-data audit of every chart.

## Author-reported approach and results

The authors frame their approach around visibility into editable components, experience, and decisions. They describe a system that organizes task observations and compares predicted effects with subsequent outcomes ([§3](https://arxiv.org/html/2604.25850v4#S3)). This is a description of the paper, not an implementation recommendation.

The authors report a Terminal-Bench 2 pass@1 increase from 69.7% to 77.0% over ten iterations, compared with their stated seed and baselines ([§4.2](https://arxiv.org/html/2604.25850v4#S4.SS2), Table 1). They report transfers to SWE-bench Verified and three alternate model families, with the stated cross-model gains ranging from 5.1 to 10.1 percentage points ([§4.3](https://arxiv.org/html/2604.25850v4#S4.SS3), Table 2 and Figure 3). The authors' component analysis reports different contributions and non-additive interactions; their attribution analysis identifies weaker prediction of regressions ([§4.4](https://arxiv.org/html/2604.25850v4#S4.SS4), Table 3 and Figure 4). These are conditional on the paper's settings, task sets and measurement definitions; they do not establish that another system will obtain the same gains.

Appendix A defines pass@1 as an average of binary outcomes across the reported task and rollout panel, and also describes a token-efficiency measure. Those are author-defined measures, not verified results in this dossier. The paper notes limits on benchmark scope, operating point, and governance in [§5](https://arxiv.org/html/2604.25850v4#S5). Further independent evaluation would require appropriately licensed artifacts, exact versions and settings, task and scoring definitions, repeated measurements, and uncertainty analysis. Their availability and rights remain unknown. The paper alone does not establish equivalence with LibreEvolve or validate an integration.
