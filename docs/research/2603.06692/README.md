# Evolving local corrections in combinatorics

This selective, independently written source record describes author-reported work. It is not a complete audit, proof verification, or scientific reproduction. The factual record is tracked in [issue #64](https://github.com/LibreEvolve/libreevolve/issues/64); broader research remains open.

## Source and integrity

Gergely Bérczi, *Evolving Local Corrections for Global Constructions in Combinatorics*, [arXiv:2603.06692v1](https://arxiv.org/abs/2603.06692v1), submitted 4 March 2026; [arXiv DOI](https://doi.org/10.48550/arXiv.2603.06692). The record lists 52 pages including the appendix and [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This record does not redistribute the paper or its code. Other artifacts and third-party material require separate rights checks.

The locally checked [versioned PDF](https://arxiv.org/pdf/2603.06692v1) is 813,934 bytes with SHA-256 `86e39ec4ae7e93dd88e1e44a0c8484c890be682ffb5396a4edb079103a68fb6f`. The complete machine-readable pin is [pins.json](pins.json). It identifies the checked bytes; a digest alone does not establish the origin or edition of another download. The existing [source-audit tool](../../source-audit.md) checks bytes and an operator-supplied edition, not rights or research results.

## Selected observations

- [Abstract and introduction](https://arxiv.org/html/2603.06692v1#S1): the paper presents three case studies using AlphaEvolve to explore local corrections for global combinatorial constructions: graph reconstruction, Latin-square parity, and Rota's Basis Conjecture. The author frames the outcomes as experimental leads rather than proofs.
- [§3.1.1](https://arxiv.org/html/2603.06692v1#S3.SS1.SSS1): the author reports a bipartite reconstruction candidate succeeding on all 1,420 benchmark cases after approximately two days. This finite benchmark result is not a general proof.
- [§4.1.1](https://arxiv.org/html/2603.06692v1#S4.SS1.SSS1): the reported Latin-square experiment considers candidate trades and uses a stability check in selecting one. This description does not validate the resulting involution.
- [§5.2.2](https://arxiv.org/html/2603.06692v1#S5.SS2.SSS2): the author reports rank-5 experiments and scores for a fixed-pool run. These results are specific to the stated setup and are not independently verified here.

## Open boundaries

This is not an inventory of all sections, tables, figures, equations or listings. Detailed assumptions, source coverage, cross-paper and implementation reconciliation, and independent review remain open. Artifact availability, rights, model versions, seeds, budgets and evaluation details require separate verification. No model, generated program, or paper experiment was run; scientific reproduction remains unknown.
