# Inference-time trajectory alignment: source dossier

## Source and rights

Boyuan Wang, Bochao Li, Minghan Wang, Yuxin Tao and Fang Kong, *Harnesses for Inference-Time Alignment over Execution Trajectories*, [arXiv:2605.21516v1](https://arxiv.org/abs/2605.21516v1), submitted 15 May 2026; [DOI](https://doi.org/10.48550/arXiv.2605.21516). The [versioned PDF](https://arxiv.org/pdf/2605.21516v1) is 2,323,632 bytes and has 35 pages. The arXiv record identifies its license as [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written summary attributes the paper and links to the license. The PDF is not redistributed here. The adjacent standard SHA-256 manifest identifies the downloaded PDF, not a scientific result. The preliminary phrase “Inference Time Trajectory Alignment” is not the paper's title.

## Claims and evidence

The following are **author-reported**, not independently reproduced. Locators refer to the versioned [HTML](https://arxiv.org/html/2605.21516v1) and PDF. The paper studies a theoretical abstraction and controlled experiments; these findings do not establish that the same outcome will hold for arbitrary systems.

- **Model (section 3, pp. 3–4):** the authors separate a workflow's ordered subgoals from guidance that reweights trajectories. Under goal consistency, they express final success in terms of conditional stage recoverability. Recoverability is defined with respect to the remaining plan; it is not an observable guarantee of success.
- **Granularity (section 4.1, pp. 5–6; appendix C.2):** a bound relates success to mismatch between requested progress and the agent's attainable progress under a step budget, subject to stated concentration and recoverability assumptions. A positive raw mismatch alone does not imply a positive retry-adjusted penalty: the bound clips after subtracting the log of the retry budget.
- **Guidance (section 4.2, p. 6; appendix C.3):** at a fixed recoverable prefix and under the paper's regularity conditions, guidance improves stage recoverability when it weights recoverable trajectories more favorably than their complement. This is a local conditional statement, not a universal claim about stronger guidance.
- **Partial coverage (section 4.3, pp. 7–8; appendix C.4):** in a homogeneous factorization, adding a stage trades its reliability cost against reduced remaining risk. The paper's unimodality conclusion also assumes diminishing returns; it warns that more complex dependencies can break this shape.
- **Experiments (section 5, pp. 8–11; appendices A–B):** the authors report non-monotonic granularity and partial-coverage patterns in a synthetic addition task, and observations on terminal-agent tasks and a controlled hallucination setup. These are reported results within the selected setups, not independent replication or evidence of general effectiveness. Figure 4 is one case study, not a population estimate.

## Coverage and limitations

Sections 1–2 provide motivation and related work; section 6 concludes. Figure 1 frames the concepts; figures 2–4 report experimental patterns and an example. Appendix A describes synthetic controls, B the real-task and hallucination setups, C the proofs and qualifications, and D the prompts. References identify prior work. The dossier deliberately omits executable workflows, prompts, generated-code tasks and operational procedures. It does not audit every equation, figure or proof, and does not assert a formal proof review. In particular, the limiting claim associated with Corollary 6 has not been independently resolved here.

**Reproduced:** source bytes were checked against the adjacent SHA-256 and byte count; this is source identity verification only. **Unknown:** independent validity of the proofs, benchmark reproducibility, performance outside the reported settings, and applicability to LibreEvolve. No model, workload, provider, benchmark or code-generation task was run for this dossier.
