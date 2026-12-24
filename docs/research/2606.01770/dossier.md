# Adaptive Auto-Harness: public research record

## Source and rights

Zewen Liu, Zhan Shi, Yisi Sang, Bing He, Minhua Lin, Tianxin Wei, Dakuo Wang, Benoit Dumoulin, Wei Jin and Hanqing Lu, *Adaptive Auto-Harness: Sustained Self-Improvement for Agentic System Deployment on Open-Ended Task Streams*. [arXiv:2606.01770v3](https://arxiv.org/abs/2606.01770v3), revised 1 November 2026; [DOI 10.48550/arXiv.2606.01770](https://doi.org/10.48550/arXiv.2606.01770). The versioned record identifies [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written summary attributes the source and does not reproduce the paper's text or figures.

The [v3 PDF](https://arxiv.org/pdf/2606.01770v3) downloaded for this record is 1,675,742 bytes. Two downloads produced the same digest in [SHA256SUMS](SHA256SUMS). To verify a local copy named `2606.01770v3.pdf`, run `sha256sum -c SHA256SUMS` in the directory containing the manifest and PDF. The PDF is not included here. A checksum identifies bytes; it does not validate scientific claims. The unversioned URL can change when the paper is revised.

## Scope and evidence status

This is a non-operational account of selected public findings, not a complete source audit. Security procedures, system prompts, implementation details and live experiments are deliberately excluded. The versioned [HTML paper](https://arxiv.org/html/2606.01770v3) supplies the locators below. PDF bytes were checked; no scientific experiment was independently reproduced. Every result below is **author-reported**; generalization and independent replication are **unknown**.

## Framework and evaluation

- The authors frame a bounded harness derived from prior experience, separating knowledge maintenance from deployment on incoming tasks. Their regret decomposition uses hypothetical oracle references at fixed history and distribution; its two terms are not directly measured component effects ([§§3.1–3.2, equations 1–6](https://arxiv.org/html/2606.01770v3#S3)).
- The proposed configuration separates persistent research state from deployable artifacts and considers alternative storage and selection arrangements. A feedback timing gate is described as a channel control, not a guarantee against all information leakage ([§§3.3–3.4](https://arxiv.org/html/2606.01770v3#S3)).
- Experiments use finite recorded streams in prediction markets, security challenges and forecasting. Comparisons share task sets and solver interfaces but do not match total evolution compute; adaptations of prior methods are not necessarily their original native systems ([§4.1](https://arxiv.org/html/2606.01770v3#S4), [Appendix C](https://arxiv.org/html/2606.01770v3#A3)).
- On PolyBench the authors report 80.9% all-task accuracy for their full system versus 22.2% for static Sonnet and 72.0% for a market-following control. All-task accuracy penalizes declining to trade, and the full system's coverage was 97.9%; these numbers do not establish performance in a live market ([Table 2](https://arxiv.org/html/2606.01770v3#S4.T2)).
- On the security benchmark the authors report 50.2% Pass@1 versus 37.2% for static Sonnet ([Table 3](https://arxiv.org/html/2606.01770v3#S4.T3)). This is a benchmark outcome only; operational details are outside this record.
- The authors report that growth in stored instructions did not consistently imply better performance, and that frozen continuations fell further behind as measured distribution shift increased in two streams. These observations do not isolate a universal causal mechanism ([§§4.2, 4.4](https://arxiv.org/html/2606.01770v3#S4)).

## Limits and open questions

The paper reports one recorded evolution history per configuration; its intervals condition on those histories, not independently repeated evolution runs. Resource costs and component effects are incompletely isolated. FutureX is exploratory because of confirmed premature answer exposure and inconsistent retrieval cutoffs. PolyBench's historical information boundaries do not establish prospective isolation; the impact of possible premature reads remains unresolved ([§6](https://arxiv.org/html/2606.01770v3#S6)). Independent reproducibility, prospective performance, total costs and long-term behavior remain unknown. No source code, dataset, provider, security workload or generated-code task was executed for this record.
