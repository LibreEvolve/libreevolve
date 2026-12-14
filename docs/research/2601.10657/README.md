# PACEvolve: source and evidence dossier

## Source identity

Minghao Yan and coauthors, *PACEvolve: Enabling Long-Horizon Progress-Aware Consistent Evolution*, [arXiv:2601.10657v2](https://arxiv.org/abs/2601.10657v2), revised 16 January 2026, [DOI:10.48550/arXiv.2601.10657](https://doi.org/10.48550/arXiv.2601.10657). The versioned arXiv record identifies the paper's license as [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written summary distributes no paper, code, data, or model artifacts. Linked artifacts have their own rights and require separate verification.

The versioned [PDF](https://arxiv.org/pdf/2601.10657v2) was independently downloaded and matched the historical catalog pin: 2,691,222 bytes, SHA-256 `fdf49e2e18905a5a836faabd43a57391faf30b4650ac6569c77f7a2469e92d61`. The adjacent standard `SHA256SUMS` checks a locally obtained file named `2601.10657v2.pdf`; the PDF is not included. A digest identifies bytes, not correctness or rights in other artifacts. Version-specific references below are to v2.

## Method and evidence

The paper describes a framework for evolutionary search using language models. Its hierarchical context management organizes and prunes history; momentum-based backtracking uses progress to decide when to revisit prior states; and collaborative evolution adapts the choice between refining a trajectory and drawing on other trajectories (sections 3–4). These are descriptions of the authors' method, not claims that LibreEvolve implements it.

The authors report experiments on LLM-SR, KernelBench and Modded NanoGPT (section 5). Those results are author-reported and have not been independently reproduced here. Comparisons depend on the paper's models, budgets, benchmarks and evaluation settings; they do not establish equivalent behavior in another system.

## Relationship and limits

LibreEvolve's [loop](../../../libreevolve/core/loop.py) is related to the general idea of coordinating candidate generation and evaluation, but this source does not establish implementation parity. The product remains an engineering preview. A scientific reproduction would require independently verified source revisions, artifact rights, task data, model configurations, prompts, budgets, and evaluation procedures, followed by separately authorized execution. No generated code, linked harness, benchmark, or model was executed for this summary.
