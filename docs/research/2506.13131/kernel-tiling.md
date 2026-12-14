# AlphaEvolve v1: kernel tiling case

This is a bounded factual reading of [Novikov et al., arXiv:2506.13131v1, §3.3.2](https://arxiv.org/html/2506.13131v1#S3.SS3.SSS2). The versioned PDF and its SHA-256 are identified in the [source record](source.md) and [manifest](SHA256SUMS). The arXiv record specifies CC BY-NC-ND 4.0; this independently written account does not include the paper, code, figure or table. The statements below describe the authors' report, not an independent reproduction.

## Task and evaluation

The case concerns a matrix multiplication kernel used in Gemini training. Its tiling heuristic chooses how to divide work for different input shapes. The authors describe optimizing that heuristic for runtime on TPU hardware while leaving the mathematical operation of the kernel unchanged. They say input shapes collected from kernel users were split in half: one half provided search targets, while the other assessed general applicability. The paper does not supply enough information here to independently reconstruct the evaluation population or its measurements. [§3.3.2](https://arxiv.org/html/2506.13131v1#S3.SS3.SSS2)

## Reported outcome and boundary

The authors report an average 23% kernel speedup against an expert-designed heuristic and a 1% reduction in overall Gemini training time. They also report that the resulting heuristic was deployed and that the optimization process took days of automated experimentation, compared with months of dedicated engineering effort. These are case-specific author reports; the described split alone does not establish performance on other workloads or hardware. No heuristic, dataset, benchmark, deployment, or training result was independently verified here. [§3.3.2](https://arxiv.org/html/2506.13131v1#S3.SS3.SSS2)

This covers one subsection only. The [selective methods and results reading](methods-results.md) and [source record](source.md) leave the complete proposition audit, source-element inventory and reproduction inputs open.

For a separate source account of Pallas block shapes and proposed correctness coverage, see [shape and correctness boundaries](pallas-shape-correctness.md).
