# ThetaEvolve: reported method and inspected source

This is a narrow source comparison, not an implementation or reproduction. The
reference is [ThetaEvolve arXiv v1](https://arxiv.org/html/2511.23473v1),
particularly §§3.3–3.4 and appendices A.1, A.4 and B.1. The public upstream
code inspected is [commit 7c12898f5d7627af403e3aca643af76199fb5c20](https://github.com/ypwang61/ThetaEvolve/tree/7c12898f5d7627af403e3aca643af76199fb5c20).
It is not established that this commit produced the paper's results. The paper
reports experiments; the observations below are static source readings, not
independent measurements. The broader paper dossier is tracked separately in
[PR #40](https://github.com/LibreEvolve/libreevolve/pull/40).

| Topic | Reported method and inspected source | Remaining gate |
| --- | --- | --- |
| Third autocorrelation | [Appendix A.4](https://arxiv.org/html/2511.23473v1#A1.SS4) describes the corrected problem and distinguishes it from the earlier comparator. The [upstream verifier](https://github.com/ypwang61/ThetaEvolve/blob/7c12898f5d7627af403e3aca643af76199fb5c20/openevolve_adapted/examples/third_autocorr_inequality/evaluators/verify.py#L100-L125) computes a bound from the maximum absolute discrete convolution and squared sum of heights. | Verify the discretization and formula against the paper and independent numerical examples before comparing scores. A shared task name alone does not establish identical objectives. |
| Circle packing | [Appendix A.1](https://arxiv.org/html/2511.23473v1#A1.SS1) describes a relaxed tolerance and conversion to strict packing. The [upstream verifier](https://github.com/ypwang61/ThetaEvolve/blob/7c12898f5d7627af403e3aca643af76199fb5c20/openevolve_adapted/examples/circle_packing_modular/evaluators/verify.py#L55-L71) permits boundary and overlap deviations of 1e-6. | Validate any converted coordinates and radii independently under the strict verifier; a relaxed pass is not a strict pass. |
| Database-level lazy penalty | [§3.3](https://arxiv.org/html/2511.23473v1#S3.SS3) describes a penalty for code equivalent to an existing database entry. In the inspected [gym scorer](https://github.com/ypwang61/ThetaEvolve/blob/7c12898f5d7627af403e3aca643af76199fb5c20/openevolve_adapted/openevolve/evolving_gym/single_task_gym.py#L521-L535), the level-2 path reaches an assertion before the database check under normal Python execution. | Establish which path and configuration generated the reported results; don't infer working level-2 behavior from the paper or unreachable statements. Python optimization can disable assertions. |
| Reward handoff | [§3.4](https://arxiv.org/html/2511.23473v1#S3.SS4) describes optional normalized reward shaping. The upstream [reward adapter](https://github.com/ypwang61/ThetaEvolve/blob/7c12898f5d7627af403e3aca643af76199fb5c20/slime/rollout/rm_hub/evolving_gym_rm.py#L15-L25) uses a low default when the normalized metric is missing; it does not use the commented-out combined-score fallback. The adapter also supports other modes. | Trace actual configured mode, missing-metric cases and training consumer end to end. The presence of a metric or adapter does not establish which reward was used in a run. |
| Full rewrite | [§3.3](https://arxiv.org/html/2511.23473v1#S3.SS3) describes edit-based generation. The [gym scorer](https://github.com/ypwang61/ThetaEvolve/blob/7c12898f5d7627af403e3aca643af76199fb5c20/openevolve_adapted/openevolve/evolving_gym/single_task_gym.py#L422-L495) asserts for its non-diff branch; other upstream paths contain rewrite handling. | Identify the selected entry point and configuration before claiming rewrite support or a paper conflict. This observation is specific to the gym path and normal assertion behavior. |

For a future comparison, record the paper version, source revision, task and
verifier identity, inputs and output digests, model and dependencies, seed,
configuration, and authorized compute budget. Independently check the
verifier and error paths before drawing benchmark conclusions. No model
training, generated-code execution, benchmark evaluation, or runtime test was
performed for this document.
