# DeepEvolve: paper evidence and limits

## Source and integrity

Gang Liu, Yihan Zhu, Jie Chen and Meng Jiang, *Scientific Algorithm Discovery by Augmenting AlphaEvolve with Deep Research*, [arXiv:2510.06056v1](https://arxiv.org/abs/2510.06056v1), submitted 7 October 2025; [DOI](https://doi.org/10.48550/arXiv.2510.06056). The [versioned article](https://arxiv.org/html/2510.06056v1) declares CC BY 4.0. Its landing page lists 25 pages, 17 figures and four tables. The checksum manifest records the independently downloaded versioned PDF, 2,681,978 bytes; the PDF itself is not included. A hash establishes byte identity, not correctness or permission for other artifacts.

## Method as reported

The paper describes an iterative system combining research and algorithm evolution. Its inputs include a problem, an initial algorithm, and instructions; research and coding agents propose and revise candidate algorithms with feedback from evaluation and debugging (§§2–3, Figure 2). The evolutionary database and agent templates are described in Appendix A. This is a description of the paper, not a claim that LibreEvolve implements the system or reproduces its results.

The evaluation covers nine tasks across several scientific domains (§4.1 and Appendix B). The authors compare initial and new algorithms and report task scores and runtimes (Table 2); they also report an agent interaction analysis (§4.3) and ablation and case studies (§4.4). The paper reports improvements to the primary score across the nine tasks. These are source-reported results; baseline comparability, repeated trials, data, implementation details and independent verification remain open.

## Questions and boundaries

- Section 4.2 says six of nine tasks improved in both effectiveness and efficiency. Counting shorter runtimes in Table 2 gives five, with four longer. This discrepancy remains unresolved; no correction to the authors' results is assumed.
- The source reports an LLM judge for qualitative dimensions (§4.2, Figure 3). Those assessments are not independent validation of scientific utility.
- Appendix C describes setup and evolution histories, and includes a code exhibit. This dossier does not reproduce the exhibit, prompts, datasets, models or weights. The paper's license does not establish the rights of linked code, data, or third-party baselines; assess those separately before reuse.
- No benchmark, model call, generated code, or scientific reproduction was run for this dossier. A checksum and documentation checks do not validate experimental claims. Exact budgets, seeds, evaluation procedures and artifact availability require separate assessment before any reproduction claim.

## Coverage

This is a factual overview, not a complete extraction. Sections 1–3 cover motivation, problem and method; §4 covers experiments; §5–6 cover related work and conclusions; appendices A–C contain implementation descriptions, benchmark descriptions and additional results. Figures, tables, equations and code exhibits are referenced through the source rather than copied. A full source audit, cross-paper integration and independent scientific reproduction remain future work.

For a local copy named `2510.06056v1.pdf`, verify integrity from this directory with `sha256sum -c SHA256SUMS`. The command reads the file only; it does not download or execute the paper or any research code.
