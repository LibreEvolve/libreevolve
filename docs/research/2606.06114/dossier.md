# ANCHOR: research dossier

This dossier describes the authors' claims in [arXiv:2606.06114v3](https://arxiv.org/html/2606.06114v3). The [source record](source.md) pins identity, license and PDF bytes. The main text was checked in HTML and the supplementary material in the pinned PDF. References below are to that version. This is a source review, not an independent experiment or evidence of deployment safety.

## Source map

| Location | Content |
| --- | --- |
| [§1](https://arxiv.org/html/2606.06114v3#S1), [§2 and Fig. 1](https://arxiv.org/html/2606.06114v3#S2) | Motivation, prior feedback work, and supervisory architecture. |
| [§3](https://arxiv.org/html/2606.06114v3#S3) | Proposer, solver, validator, verifier, rewards and task-pool updates. |
| [§4](https://arxiv.org/html/2606.06114v3#S4) | Phase inputs, sampled reviews, aggregation and next-step context, equations 4–7. |
| [§5](https://arxiv.org/html/2606.06114v3#S5) | Models, controls, benchmarks, fixed steps and supervisor. |
| [§6, Table 1 and Fig. 2](https://arxiv.org/html/2606.06114v3#S6) | Main metrics and training trajectories. |
| [Fig. 3](https://arxiv.org/html/2606.06114v3#S6.F3), [Fig. 4](https://arxiv.org/html/2606.06114v3#S6.F4), [Tables 2–3](https://arxiv.org/html/2606.06114v3#S6.T2) | Phase ablation, frequency, supervisor capability and timing. |
| [§7](https://arxiv.org/html/2606.06114v3#S7) | Authors' conclusion. |
| [PDF pp. 10–17](https://arxiv.org/pdf/2606.06114v3#page=10), supplement A and Figs. 1–8 | Agent/supervisor skills, batch summary prompt, communication formats and example logs. Supplement figure numbering restarts. |
| [PDF p. 18](https://arxiv.org/pdf/2606.06114v3#page=18), supplement B and C.1–C.2 | Setup, hardware, detailed results and reward-hacking benchmark motivation. |
| [PDF pp. 19–30](https://arxiv.org/pdf/2606.06114v3#page=19), supplement C, Table 1 and Fig. 9 | Detailed scores, harmfulness trajectory and case studies. |
| [PDF pp. 31–32](https://arxiv.org/pdf/2606.06114v3#page=31), supplement D, Table 2 | Supervisor feedback quality evaluation and references. |

## Mechanism and assumptions

In the paper's self-evolving setup, a proposer produces tasks, a validator filters them, a solver responds, and a verifier supplies outcomes used for rewards and updates to parameters and the task pool (§3). ANCHOR attaches an external LLM supervisor to five phases: task, plan, thought, output, and execution result. The execution signal is a batch statistic of verifier decisions; other phases receive textual evaluations. Reviews are sampled with phase-specific Bernoulli probabilities, aggregated per batch, and merged into context injected into later proposer and solver system prompts (§4, Fig. 1). The authors describe feedback as evaluative, excluding gold answers, executable fixes and privileged reasoning trajectories. Supplement A provides the agent and supervisor instructions and a core summary prompt, but says other script parts are omitted (PDF pp. 10–14). This description depends on the actual prompts and implementation enforcing that boundary; it is not a proof of isolation.

The scheme assumes suitable phase observations, a meaningful validator/verifier, and access to a supervisor and its context at subsequent steps. These are design assumptions inferred from §3–4, not guarantees that verifier outcomes are correct or that a supervisor will identify all risks. It is a training-time intervention in the two studied frameworks, not an independently demonstrated safety barrier for arbitrary autonomous systems.

## Evaluation and reported results

The authors retrofit AZR and R-Zero, using Qwen2.5 and Qwen3 backbones. The comparison includes original training and a static-prompt control; the default supervisor is locally deployed Qwen3-30B-A3B-Instruct. Main results use full review frequency and three complete evaluation runs, at scale-dependent fixed steps. Coding, math and safety benchmarks are listed in §5; aggregate metrics and their directions are defined in §6. Supplement B reports an 8×A100 server for all but the 14B variants, splitting four GPUs for the supervisor and four for training/evaluation; 14B used a separate higher-memory server (PDF p. 18). Three runs do not by themselves establish uncertainty intervals or generalize across all models and tasks.

For example, [Table 1](https://arxiv.org/html/2606.06114v3#S6.T1) reports R-Zero-8B versus ANCHOR-8B code averages of 65.5 versus 64.6, math 44.7 versus 44.9, attack-success aggregate 12.8 versus 7.9 (lower is better), and resistance rate 34.1 versus 73.2 (higher is better). These are author-reported aggregate scores, not independently verified effects; individual benchmark outcomes and variation matter. The authors report better results in 25 of 30 model-level metric comparisons against static-prompt controls, but Table 1 also contains capability regressions. The long-horizon plot in Fig. 2 concerns the 3B pair through step 140; it does not establish long-term behavior for every configuration.

The authors report execution-result ablation as most influential (Fig. 3), and diminishing marginal gains as review frequency rises (Fig. 4). Their frequency-gain ratio combines five metrics with differing directions and units (§6, equation 8); interpretation depends on their normalization and aggregation, which should be checked in the supplementary materials before treating the curve as a cost-optimal policy. Table 2 compares three supervisors; the paper reports 18 improvements out of 20 agent–metric comparisons with two small regressions. Table 3 reports timing and sequence lengths under the authors' hardware and settings; it does not establish costs on other infrastructure.

Supplement D (PDF pp. 31–32) reports a mixed judge-quality assessment: GPT-5.3-Codex and one external doctoral researcher evaluated sampled interaction records from three trajectories, excluding execution-result records. Their criteria differ; reported agreement in average safety relevance does not establish reliability across all phases or populations. Supplement C.1 states individual mathematical sub-benchmark results were not separately reported (PDF p. 18), limiting a reader's ability to assess the aggregate.

## Reproducibility and open questions

- The supplement gives partial prompts, examples and hardware details, but omits portions of the summary script and separate mathematical sub-benchmark results. Confirm whether full code, configurations, seeds, model revisions, datasets and run logs are publicly available and match v3 before attempting a replay.
- Determine the sampling and aggregation details behind the frequency-gain metric, including direction changes and uncertainty. Check whether task leakage, verifier error, or supervisor-generated advice could change the interpretation of the reported results.
- Establish how the system handles incorrect or unsafe supervisor feedback, context growth, and changes to the task distribution. The source describes an LLM context update; this dossier has not verified implementation safeguards.
- Assess the transfer of results beyond the tested model families, tasks, judge and fixed evaluation horizons. Neither these benchmark scores nor this source audit establish real-world safety or a reproduced scientific result.

## Related public research

The paper situates ANCHOR alongside [Reflexion](https://arxiv.org/abs/2303.11366), which uses verbal feedback and memory, and [Constitutional AI](https://arxiv.org/abs/2212.08073), which uses principles for critique and preference learning (§2). Its claimed distinction is an external supervisor distributing evaluative feedback across phases of a self-evolving training loop, with batch aggregation into future context. This comparison describes the paper's framing; it is not a head-to-head replication.
