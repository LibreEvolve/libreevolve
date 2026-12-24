# Fault2Flow: public source record

Yafang Wang, Yangjie Tian, Xiaoyu Shen, Gaoyang Zhang, Jiaze Sun, He Zhang, Ruohua Xu and Feng Zhao, *Fault2Flow: An AlphaEvolve-Optimized Human-in-the-Loop Multi-Agent System for Fault-to-Workflow Automation*, [arXiv:2511.12916v1](https://arxiv.org/abs/2511.12916v1), submitted 17 November 2025; [arXiv DOI 10.48550/arXiv.2511.12916](https://doi.org/10.48550/arXiv.2511.12916). The arXiv record identifies [CC BY-NC-ND 4.0](https://creativecommons.org/licenses/by-nc-nd/4.0/) for the article. This independently written factual summary does not redistribute the paper, figures, tables, data or code; it grants no rights to those materials.

The [versioned PDF](https://arxiv.org/pdf/2511.12916v1), retrieved on 14 December 2026, was 6,489,403 bytes. Its SHA-256 is `7319d8cc2bba103c7e508a1017b79e59a9446cab21e229760ba6b0f83945b477`. The adjacent standard manifest identifies these retrieved bytes; it does not authenticate the publisher or grant reuse rights. The PDF is not included. With a local copy named `2511.12916v1.pdf` in this directory, run `sha256sum -c SHA256SUMS`. Investigate any mismatch rather than silently changing the pin.

## Source map and reported findings

[Sections 1–2](https://arxiv.org/html/2511.12916v1#S2) introduce the motivation and architecture; [§3](https://arxiv.org/html/2511.12916v1#S3) describes a demonstration; [§4](https://arxiv.org/html/2511.12916v1#S4) presents evaluation and Table 1; §§5–6 discuss future work and data ethics. Figures 1–3 illustrate the architecture, an optimization example and the demonstration. This map is an initial guide, not an exhaustive claim inventory.

The authors describe a human-reviewed multi-agent pipeline that structures source material into fault trees and produces workflow definitions. Their description includes an evolutionary optimization stage and a verification loop (§2). These are claims about the paper's system, not evidence that LibreEvolve implements it or that the original AlphaEvolve system was used unchanged.

The evaluation describes 16 expert-designed transformer fault-tree cases and compares workflow-generation configurations (§4). Table 1 reports topology and reachability scores of 1.0 and 16 successes for each of four Fault2Flow configurations; the two end-to-end rows report lower values for these measures. The authors used GPT-5 to judge readability and semantic fidelity. The reported topology and reachability equations measure coverage of reference edges and paths, respectively; perfect coverage alone does not rule out extra generated edges or paths. The table also reports token counts, which alone do not establish runtime or resource cost.

## Verification boundary

The source's identity and downloaded byte digest were checked. Method descriptions and evaluation outcomes are author-reported, not independently reproduced. The paper does not provide a complete runnable snapshot, per-case outputs, exact specialist prompts, judging logs, repetition records or an isolated optimizer comparison sufficient to establish the causal effect of that stage. This record does not establish deployment behavior, generalization, scientific reproduction, or rights to distribute source or third-party materials. No model calls, generated code, workflow activation or benchmark runs were performed.
