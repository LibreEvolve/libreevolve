# FHE on TPU: source dossier

Gorantala, Tong, Ali, Li, Katz, Kun, Steinke, Thakurta, Walker and Yazdanbakhsh, *Adapting AlphaEvolve to Optimize Fully Homomorphic Encryption on TPUs*, [arXiv:2605.14718v1](https://arxiv.org/abs/2605.14718v1), submitted 14 May 2026; [DOI](https://doi.org/10.48550/arXiv.2605.14718). The [versioned HTML](https://arxiv.org/html/2605.14718v1) identifies the paper as [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The descriptions below are independently written, attributed summaries; no paper text, figures, tables or code are redistributed. The license of any separately linked code requires its own review.

The public versioned PDF retrieved for this record was 1,695,157 bytes. [SHA256SUMS](SHA256SUMS) records its digest in standard format; the PDF itself is not included. A digest identifies bytes and detects changes; it does not authenticate their provenance. The public arXiv record is the source for citation and license, and the downloaded bytes matched the historical digest. A later version or different PDF rendition may differ.

## Source map and reported method

- [Abstract and §I](https://arxiv.org/html/2605.14718v1#S1): motivation and author-reported outcomes for three FHE operations.
- [§II](https://arxiv.org/html/2605.14718v1#S2): AlphaEvolve, TFHE and CKKS context, TPU execution, JAX/Pallas, XLA and profiling.
- [§III](https://arxiv.org/html/2605.14718v1#S3): reference programs and prompts, candidate evaluation, correctness and security checks, latency feedback and human review. The paper describes physical TPU measurements excluding XLA compilation time; it does not establish that tests alone prove security or equivalence.
- [§IV](https://arxiv.org/html/2605.14718v1#S4): Jaxite and CROSS workloads, reported testing and setup, performance comparison, and examples of implementation changes. The authors describe negative measured kernel latency as the optimization score and report 100 TPUv5e chips for the evolution process.
- [§V–VI](https://arxiv.org/html/2605.14718v1#S5): related work, lessons and future work. The appendices contain prompt material; they are not copied here.

The paper describes a search over implementations using measured hardware feedback, correctness checks and profiling. Its examples discuss parameter reuse, memory/compute scheduling, type conversions and tiling. These are authors' descriptions of their work, not independently verified causal conclusions or instructions for reproducing the system. The authors report that functional equivalence checking remains an open research problem (§III-D).

## Results and boundaries

The abstract reports 2.5× lower TFHE bootstrap latency and 1.31× and 1.18× improvements for CKKS rotation and multiplication, respectively, relative to the authors' baseline. Table I rounds the rotation result to 1.3×. These figures are source claims on the reported hardware and workloads, not independently reproduced measurements or claims about LibreEvolve. The paper's stated checks and security properties have not been independently audited here. The source does not by itself establish identical baselines, workloads, costs or outcomes in another environment.

This dossier is a source-grounded overview, not a complete primary-text inventory, implementation, security assessment or scientific reproduction. No TPU experiments, model calls, generated code, benchmarks or cryptographic verification were run. Reproduction status remains unknown. More detailed source analysis, code or data reuse requires separate provenance and rights review; no third-party artifacts are included.
