# HarnessFix: public source record

Mengzhuo Chen, Junjie Wang, Zhe Liu, Yawen Wang and Qing Wang, *From Failed Trajectories to Reliable LLM Agents: Diagnosing and Repairing Harness Flaws*, [arXiv:2606.06324v1](https://arxiv.org/abs/2606.06324v1), submitted 4 June 2026. This record covers v1; the arXiv record also lists a later v2. The [v1 HTML](https://arxiv.org/html/2606.06324v1) states [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The descriptions below are independently written and are not endorsed by the authors. Rights for other artifacts have not been established.

## Source identity

The independently downloaded [versioned PDF](https://arxiv.org/pdf/2606.06324v1) is 2,363,715 bytes. `SHA256SUMS` contains the full digest in the standard `sha256sum` format. The checksum identifies these retrieved bytes; it does not establish the correctness of the paper or independently prove the edition. The versioned URL and paper's v1 notice supply the edition identification. The PDF is not redistributed here.

## Selected source map and reported findings

- [Sections I–II](https://arxiv.org/html/2606.06324v1#S1) frame an agent harness as infrastructure around a model, and distinguish several responsibilities of that infrastructure.
- [Section III](https://arxiv.org/html/2606.06324v1#S3) describes a trace-based representation, diagnosis of recurring failures, scoped changes and validation. This is a high-level account of the authors' proposed method, not an instruction to operate it.
- [Section IV](https://arxiv.org/html/2606.06324v1#S4) describes four benchmark domains and train, validation and held-out test splits. It reports using one base model for the main comparison. These design details are author-reported, not independently verified.
- [Section V and Table III](https://arxiv.org/html/2606.06324v1#S5) report held-out successes for the selected initial harness and HarnessFix respectively: 45 and 57 of 100 on SWE-Bench Verified; 6 and 9 of 34 on Terminal-Bench 2.0 Verified; 26 and 37 of 60 on GAIA; and 33 and 38 of 90 on AppWorld. These are author-reported outcomes for the particular settings and splits, not verified effects or general guarantees. The comparison with other baselines is also reported there.
- [Section V-B](https://arxiv.org/html/2606.06324v1#S5.SS2) reports ablations on the same held-out splits. These are observational results of the authors' study; this record does not establish causal generality.

## Evidence boundaries

The PDF's length and digest were independently checked against the manifest. No benchmark, model, generated code, provider call, or harness workflow was run. The reported results, baseline comparability, statistical uncertainty and artifact availability remain unverified. This selective source record is not a complete figure, table, equation or implementation audit, and does not establish equivalence with any LibreEvolve system. Operational procedures, code and task data are outside its scope.
