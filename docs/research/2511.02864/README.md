# Mathematical exploration and discovery at scale

This initial source review describes selected author-reported methods and results. It is not a complete dossier, independent verification, or a scientific reproduction. The remaining work is tracked in [issue #59](https://github.com/LibreEvolve/libreevolve/issues/59).

## Source and integrity

Bogdan Georgiev, Javier Gómez-Serrano, Terence Tao and Adam Zsolt Wagner, *Mathematical exploration and discovery at scale*, [arXiv:2511.02864v3](https://arxiv.org/abs/2511.02864v3), revised 22 December 2025; [arXiv DOI](https://doi.org/10.48550/arXiv.2511.02864). The record lists 81 pages and 35 figures and links [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written review does not redistribute the paper or its code; linked software, third-party content and other artifacts require their own rights checks.

The locally checked [versioned PDF](https://arxiv.org/pdf/2511.02864v3) has 12,141,713 bytes with its SHA-256 recorded in [SHA256SUMS](SHA256SUMS). Run `python3 docs/research/2511.02864/verify_source.py /path/to/2511.02864v3.pdf` to compare local bytes. The checksum identifies the checked bytes; it does not establish the origin or edition of another download, rights, or research results.

## Selected observations

- [Introduction §§1.3–1.4 and §2](https://arxiv.org/html/2511.02864v3#S1): in search mode the population contains search heuristics, scored by the best construction found in a fixed time budget; a heuristic may improve the current best construction. In generalizer mode a program is evaluated over a range of input sizes. Finite evaluation alone does not establish a formula for all sizes.
- [§1.5](https://arxiv.org/html/2511.02864v3#S1): the authors describe a finite-field Kakeya pipeline involving AlphaEvolve, Deep Think and a Lean formalization using AlphaProof. This is a case-specific report; no proof artifact was independently checked here.
- [§3](https://arxiv.org/html/2511.02864v3#S3): the paper studies resource and model tradeoffs using particular tasks and runs. Those comparisons depend on their budgets and settings and do not establish universal cost or performance.
- [§4 and Problem 6.6](https://arxiv.org/html/2511.02864v3#S4): the authors describe numerical evaluation failures for irregular candidate functions. A high score alone therefore need not establish a valid mathematical result.
- [Abstract and §6](https://arxiv.org/html/2511.02864v3#S6): the authors report a study spanning 67 problems, including matches to known results, improvements and misses. These are reported outcomes, not independently reproduced claims.

## Structured findings and comparison

The offline [findings record](findings.json) separates author reports from an independent inference, records assumptions and unresolved checks, and connects Problem 6.6 to [`ae-math-06` in the follow-on catalog](../../../libreevolve/problems/benchmarks/followon_67/followon_67_problems.json). That entry is contract-only; its floating-point score is not a verified mathematical bound. See also the [AlphaEvolve v1 methods record](../2506.13131/methods-results.md).

A per-heuristic time limit does not establish equal total search budgets across the papers. Their problem sets, denominators and success measures also need reconciliation: rediscovering or improving known results is different from evaluating a program across sizes. Neither reported rates nor resource use can safely be compared as matched experiments without checking the tasks, evaluators, models, compute accounting and run protocols. These records are source readings, not reproduction evidence.

## Open boundaries

The above is a selective reading, not an inventory or verification of all sections, figures, tables, equations, or listings. Individual results still need precise witnesses, assumptions, source locators, comparisons and independent validation. Artifact availability, licenses, model versions, seeds, budgets and evaluator details require case-by-case checks. Cross-paper and public-implementation reconciliation, citation and traceability validation, and independent integration review remain open. No models, generated programs, or paper experiments were run for this record.
