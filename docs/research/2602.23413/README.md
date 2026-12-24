# EvoX: source and evidence dossier

## Source identity and integrity

Shu Liu et al., *EvoX: Meta-Evolution for Automated Discovery*, [arXiv:2602.23413v2](https://arxiv.org/abs/2602.23413v2), submitted 26 February 2026 and revised 16 March 2026. The [versioned HTML](https://arxiv.org/html/2602.23413v2) identifies the paper's license as CC BY 4.0. This is an independently written summary; it distributes no paper, code, models, weights or benchmark data. The HTML and PDF are primary sources; section references below refer to v2.

The [versioned PDF](https://arxiv.org/pdf/2602.23413v2), independently downloaded for this dossier, was 4,626,948 bytes and matched the historic catalog SHA-256. The adjacent `SHA256SUMS` is a standard checksum manifest for a locally obtained file named `2602.23413v2.pdf`. The checksum identifies bytes, not the truth of their contents or the rights to reuse separately linked artifacts. The PDF is not included here.

## Method and evidence

Sections 3–4 and Algorithm 1 describe two coupled processes. An inner process uses a search strategy to select past candidates and specify variation, then evaluates generated candidates and records scores and feedback. An outer process assesses progress over windows and, when progress stalls, proposes and validates an updated search strategy using strategy history and population information. The strategy controls search context; it is distinct from training the generator itself. Section 5 illustrates the approach on a signal-processing problem.

Section 6 and its tables report experiments across mathematical, systems, algorithmic and research tasks; Appendix A describes benchmarks. For the eight mathematical tasks, §6.1 reports mean and best outcomes across three independent runs with two model backbones. Open methods use 100 iterations under the same backbone; AlphaEvolve results come from its publication and its iteration budget is not specified (§6.1), so the comparison is not a matched-cost replay. The authors report that EvoX achieved the best or tied-best result on seven of eight mathematical tasks under GPT-5 and all eight under Gemini-3.0-Pro. These are author-reported results under the paper's setup, not independently verified findings. Section 6.4 describes ablations and a cost-quality comparison; Appendix B includes additional results.

The paper links [SkyDiscover](https://github.com/skydiscover-ai/skydiscover) as code. That repository is a separate source: its revision, license, dependencies, and correspondence to a particular experiment require separate verification before any reuse. No linked code was run or incorporated for this dossier.

## Relationship and limits

The paper presents an adaptive search strategy. LibreEvolve's [loop](../../../libreevolve/core/loop.py) and [population implementation](../../../libreevolve/population/islands.py) are related engineering concepts, not evidence of the same strategy, infrastructure or outcomes. The supported product remains an engineering preview. This dossier does not establish implementation parity or reproduce a scientific result.

A reproduction would require independent verification of the exact source revision and artifact rights, task data, evaluation protocols, model versions, prompts, selection settings, budgets and run histories, followed by separately authorized execution and validation. Their presence or absence in all external materials has not been audited here. No model calls, generated code execution, benchmarks or scientific reproduction were performed.
