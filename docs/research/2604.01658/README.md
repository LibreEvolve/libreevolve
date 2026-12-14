# CORAL: public source record

Ao Qu and coauthors, *CORAL: Towards Autonomous Multi-Agent Evolution for Open-Ended Discovery*, [arXiv:2604.01658v2](https://arxiv.org/abs/2604.01658v2), 17 May 2026; [DOI: 10.48550/arXiv.2604.01658](https://doi.org/10.48550/arXiv.2604.01658). The [versioned HTML](https://arxiv.org/html/2604.01658v2) identifies the paper as CC BY 4.0. The arXiv record lists a later v3; this record describes v2 only. The full author list is in the source. This document contains independently written descriptions, not the paper, its code, data, or models; their respective rights must be checked before reuse.

## Source integrity

The [versioned PDF](https://arxiv.org/pdf/2604.01658v2) is pinned in [pins.json](pins.json): 3,096,184 bytes, SHA-256 `6baf82f122d884380dea1ce2a20a92fd4e75216f430f652819d56bb2b893085c`. The repository's `python3 -m libreevolve.source_audit` compares this manifest to a local inventory containing the source ID, operator-supplied edition and file path. A matching hash identifies bytes; it does not independently establish their edition, rights, correctness, or scientific validity.

## Selective reading

- In section 3, the authors describe long-running agents that explore and exchange knowledge through persistent shared memory, with asynchronous execution and periodic interventions. They describe isolation and evaluator separation as safeguards. This is a description of the paper, not a security assessment.
- In sections 4.1–4.4, the authors compare autonomous and multi-agent variants with fixed evolutionary-search baselines across mathematical, algorithmic, and systems tasks. The abstract reports improvements on ten tasks and a kernel score changing from 1,363 to 1,103 cycles. These are author-reported results, with the scope and conditions in the source; they have not been independently reproduced here.
- Appendix D.3 describes corrections to several task evaluators. Those corrections matter when interpreting comparisons with prior scores. This record does not independently validate the evaluators or their effects.

## Boundaries

This is a selective source record, not a complete inventory of the paper, an implementation prescription, or evidence that LibreEvolve implements CORAL. The source's methods, metrics, budgets, results, evaluator changes, and later revision have not been independently checked in full. No model, generated code, benchmark, or scientific experiment was run for this record. Scientific reproduction remains unknown.
