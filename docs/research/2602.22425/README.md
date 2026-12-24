# ArchAgent: public source record

This is an independently written reading record of a public paper, not a LibreEvolve feature or an independent scientific reproduction.

## Source and integrity

Raghav Gupta et al., [*ArchAgent: Agentic AI-driven Computer Architecture Discovery*](https://arxiv.org/abs/2602.22425v1), arXiv:2602.22425v1, 25 February 2026. The [versioned HTML](https://arxiv.org/html/2602.22425v1) and [PDF](https://arxiv.org/pdf/2602.22425v1) are primary sources; section references below refer to v1. The arXiv record identifies the paper's license as [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This record paraphrases the paper and includes no figures, tables, code, or paper text. Third-party artifacts can have separate terms.

The `SHA256SUMS` file records the digest of the 885,845-byte v1 PDF examined for this record. The PDF is not redistributed here. A checksum identifies bytes; it does not establish scientific correctness or permission to redistribute other material.

## Scope and method

In [§2–3](https://arxiv.org/html/2602.22425v1#S3), the authors describe an AlphaEvolve-based system for searching computer architecture designs, with a language model proposing candidate code and a simulator supplying evaluation feedback. The paper applies the system to cache replacement policies. The description is a source reading, not evidence that this repository implements the system.

The authors describe single-core policy search and ablations in [§4](https://arxiv.org/html/2602.22425v1#S4), runtime-configurable workload-specific tuning in [§5](https://arxiv.org/html/2602.22425v1#S5), and multicore experiments on Google Workload Traces in [§6](https://arxiv.org/html/2602.22425v1#S6). The paper discusses limitations and evaluator integrity in [§3.5](https://arxiv.org/html/2602.22425v1#S3.SS5) and [§7](https://arxiv.org/html/2602.22425v1#S7); this record intentionally omits operational details.

## Author-reported results and boundaries

The authors report in the [abstract](https://arxiv.org/abs/2602.22425v1) an IPC improvement of 0.9% over their prior state-of-the-art comparator on single-core SPEC06, and 5.3% on public multicore Google Workload Traces. They also report a 2.4% improvement from workload-specific tuning on SPEC06. These are claims under the paper's particular workloads, baselines and evaluation conditions, not independently checked results or general performance guarantees. Consult the corresponding sections for the authors' methodology and qualifications.

No benchmark, generated code, model, or scientific experiment was run for this record. Source identity and descriptive citations do not reproduce the search, verify the metrics, or establish availability and rights for every workload or artifact. Any future research must establish its own permissions and evaluation conditions; scientific reproduction remains unknown.
