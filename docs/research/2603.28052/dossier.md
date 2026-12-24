# Meta-Harness: public source record

Yoonho Lee, Roshen Nair, Qizheng Zhang, Kangwook Lee, Omar Khattab and Chelsea Finn, *Meta-Harness: End-to-End Optimization of Model Harnesses*, [arXiv:2603.28052v1](https://arxiv.org/abs/2603.28052v1), submitted 30 March 2026; [DOI](https://doi.org/10.48550/arXiv.2603.28052). The arXiv record lists v1 and links [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This document is an independently written summary, with attribution and source links; it does not include the paper or its figures, code, datasets, or benchmark artifacts. The paper's license does not establish the reuse rights of separately sourced materials.

A direct download of the [versioned PDF](https://arxiv.org/pdf/2603.28052v1) on 14 December 2026 measured 1,078,140 bytes. `SHA256SUMS` records its full SHA-256. To check a separately downloaded file, place it under the manifest's filename and run `sha256sum -c SHA256SUMS` in that directory. This checks bytes against the recorded digest; it does not itself establish origin, edition, rights, or correctness of claims.

## Research context

- [Section 3](https://arxiv.org/html/2603.28052v1#S3) formulates the goal as maximizing expected task reward for a fixed model and describes comparing multiple objectives on a Pareto frontier. The paper describes using prior candidate code, scores and traces as feedback for a proposer. This is a descriptive account, not an implementation or endorsement of autonomous execution.
- [Section 4.1 and Table 2](https://arxiv.org/html/2603.28052v1#S4.SS1) report online classification on three datasets. The authors report average accuracy of 48.6% for their method versus 40.9% for ACE, and 11.4 versus 50.8 thousand additional context tokens. These are results under the paper's evaluation conditions, not a general performance guarantee.
- [Section 4.2 and Table 6](https://arxiv.org/html/2603.28052v1#S4.SS2) report a single search-selected retrieval harness evaluated on 200 IMO-level problems across five models. The authors report a 4.7 percentage-point mean gain over no retrieval. One model was used during search; the other four were not. The paper describes a search set, a held-out problem set and its own decontamination procedure; none has been independently audited here.
- [Section 4.3](https://arxiv.org/html/2603.28052v1#S4.SS3) reports a coding benchmark result. Search and final evaluation used the same 89-task benchmark, limiting what that result establishes about held-out generalization. No task procedures, configurations or benchmark artifacts are reproduced here.
- [Section 2](https://arxiv.org/html/2603.28052v1#S2) compares the authors' approach with prior work including AlphaEvolve and OpenEvolve; it does not establish equivalence to LibreEvolve.

## Evidence and limits

**Independently checked:** the public arXiv metadata and license link, and the size and digest of the downloaded PDF. The checksum records that observation, not an independent test of the research.

**Author-reported:** the method, experimental setup and results above. **Unknown or not checked:** scientific reproduction, statistical robustness, full source coverage, third-party artifact rights and compatibility with LibreEvolve. The paper's appendices, figures and individual citations have not been comprehensively audited. No model, generated code, benchmark, provider call or scientific experiment was run for this record.
