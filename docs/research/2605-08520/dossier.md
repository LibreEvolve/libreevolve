# FlashEvolve: source and evidence dossier

Zhengding Hu, Mingge Lu, Zhen Wang, Jixuan Ruan, Chang Chen, Zaifeng Pan, Yue Guan, Ruiyi Wang, Zhongkai Yu, Chao Zhang and Yufei Ding, *FlashEvolve: Accelerating Agent Self-Evolution with Asynchronous Stage Orchestration*, [arXiv:2605.08520v1](https://arxiv.org/abs/2605.08520v1), submitted 8 May 2026; [DOI](https://doi.org/10.48550/arXiv.2605.08520). The abstract page states an [arXiv nonexclusive distribution license](https://arxiv.org/licenses/nonexclusive-distrib/1.0/); it is not a general reuse license. This independently written factual record does not redistribute paper text, figures, tables, code or model artifacts. Rights for other artifacts require separate assessment.

The v1 PDF independently fetched from [arXiv](https://arxiv.org/pdf/2605.08520v1) was 627,860 bytes. Its SHA-256 was `668cb80b2c72e1e2c9a296df9c35f4965f79f03b095310e738c012b6106b0e08`. This identifies the inspected bytes; it does not authenticate results or establish reuse rights. The PDF is not included here.

## Source map and author-reported claims

The paper's [introduction](https://arxiv.org/html/2605.08520v1#S1) and [background](https://arxiv.org/html/2605.08520v1#S2) motivate work on delays in staged agent evolution. The authors describe asynchronous workers and queues, version-aware handling of stale artifacts, speculative completion and adaptive control in [section 3](https://arxiv.org/html/2605.08520v1#S3). These are descriptions of the proposed system, not evidence of equivalence to LibreEvolve or to other systems.

The [evaluation](https://arxiv.org/html/2605.08520v1#S4) describes GEPA experiments, ablations, and applications to ACE and Meta-Harness. The abstract reports proposal throughput increases of 3.5× for local vLLM and 4.9× for API serving against synchronous GEPA. These are the authors' reported results under their setup, not independently verified general performance guarantees. Consult the paper for measurement definitions, conditions and limitations.

## Boundaries and open work

This is a limited source map, not an exhaustive audit of every figure, equation, implementation detail or dependency. No experiments, model calls, generated code, benchmarks or scientific reproduction were performed. Availability and rights of external code, data and models have not been assessed. Further primary-text review and independently authorized empirical work are needed before making implementation or reproduction claims.
