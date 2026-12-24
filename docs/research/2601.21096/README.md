# Magellan: public source record

Hongzheng Chen, Alexander Novikov, Ngân Vũ, Hanna Alam, Zhiru Zhang, Aiden Grossman, Mircea Trofin, and Amir Yazdanbakhsh, *Magellan: Autonomous Discovery of Novel Compiler Optimization Heuristics with AlphaEvolve*, [arXiv:2601.21096v1](https://arxiv.org/abs/2601.21096v1), submitted 28 January 2026; [DOI](https://doi.org/10.48550/arXiv.2601.21096). The source is licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/); the descriptions below are independently written from that source. They are not endorsed by the authors.

## Source identity

The [version 1 PDF](https://arxiv.org/pdf/2601.21096v1) retrieved for this record is 1,483,119 bytes. Its SHA-256 is listed below. This identifies the retrieved bytes; it does not establish the truth of the paper's claims or grant rights to other materials.

```text
4619366bb337eb723bbe882d9efd07d8f57dca53e95fb7e1de6788a011e7f8bb  2601.21096v1.pdf
```

## Scope and source map

- [Section 2](https://arxiv.org/html/2601.21096v1#S2) describes a cycle of policy proposals, local evaluation, hyperparameter tuning and feedback. It combines a language-model coding agent with evolutionary search and tuning to explore compiler heuristics.
- [Section 3.1](https://arxiv.org/html/2601.21096v1#S3.SS1) describes the binary-size inlining case, including comparisons and generalization analyses. [Section 3.2](https://arxiv.org/html/2601.21096v1#S3.SS2) covers performance-oriented inlining. [Section 3.3](https://arxiv.org/html/2601.21096v1#S3.SS3) describes preliminary work on other compiler problems.
- The authors report improvements against selected baselines on their studied tasks; these are their results under their conditions, not a universal performance guarantee. See the case studies and figures in section 3 for definitions and limitations.
- [Section 5](https://arxiv.org/html/2601.21096v1#S5) discusses limitations and future work. The appendices contain example generated policies; this record does not reproduce those listings.

## Boundaries and unresolved work

This is a compact source-identity and descriptive record, not an exhaustive page-level audit or a scientific reproduction. No model, generated code, compiler benchmark, or experiment was run. Availability, rights and exact versions of the authors' benchmarks, implementations, workloads and supporting artifacts have not been independently established here. Reported performance, generalization and cost remain unverified; a future evaluation would require separately authorized resources and appropriate rights. This record does not establish equivalence to AlphaEvolve or to any LibreEvolve implementation.
