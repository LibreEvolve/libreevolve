# ThetaEvolve: source dossier

## Identity and scope

[ThetaEvolve: Test-time Learning on Open Problems](https://arxiv.org/abs/2511.23473v1), Yiping Wang et al., arXiv:2511.23473v1, submitted 28 November 2025. The [versioned HTML](https://arxiv.org/html/2511.23473v1) supplies the section locators below; the [PDF](https://arxiv.org/pdf/2511.23473v1) is 30 pages and 3,949,612 bytes. Its SHA-256 is `8e74933b2a4dddbf80a063fb88438c95b62b982a5167bbb77213ce1e3839715d`. The paper declares CC BY 4.0. The [authors' public implementation](https://github.com/ypwang61/ThetaEvolve) declares Apache-2.0; this dossier does not copy its code or establish that any particular release generated the results.

Run `python3 docs/research/thetaevolve/verify_source.py /path/to/2511.23473v1.pdf` to check the source bytes against the standard [SHA-256 manifest](SHA256SUMS). A digest match is not a verification of scientific claims. This is a source-based synthesis, not an independent reproduction. The source citations below support **author-reported** methods and outcomes; reproduction questions remain open.

## Method and architecture

ThetaEvolve adapts a program-evolution loop to batched inference and optional test-time reinforcement learning. A task supplies an initial program, problem information and a verifier. The database selects parents; a prompt builder sends them to one language model; generated SEARCH/REPLACE edits are applied to parents; a verifier scores children; and the database inserts them sequentially, reorganizing after each insertion. The resulting scores can also train the model. The paper describes these boundaries in [§2–3.2](https://arxiv.org/html/2511.23473v1#S2), Figure 1 and Appendix C. It uses a population capacity of 10,000 and optionally prompts with only the parent. With B parents and n responses each, a batch generates B×n candidates. This is a description of the paper, not a claim of LibreEvolve parity.

[§3.3, equation 1](https://arxiv.org/html/2511.23473v1#S3.SS3) assigns distinct negative scores for missing edits, unchanged code, failure to produce a solution, and invalid solutions; it also penalizes code equivalent after comment removal to a database entry. The optional [§3.4, equations 2–4](https://arxiv.org/html/2511.23473v1#S3.SS4) reward transformation preserves negative scores, and otherwise clips and scales a task-specific normalized objective. Exact equivalence semantics, ordering and verifier behavior must be tested against a pinned implementation, not inferred from the high-level description.

## Evaluation and limits

[§4.1](https://arxiv.org/html/2511.23473v1#S4.SS1) reports ProRL-1.5B-v2 and DeepSeek-R1-0528-Qwen3-8B, B=32, n=16, maximum response length 16,384, temperature 1.0, at most 16 concurrent verifiers, and seeds 42, 1234 and 3407 for main experiments. The paper reports GRPO with asymmetric clipping and its optimizer settings there. Five tasks are described: circle packing, three autocorrelation inequalities, and a Hadamard matrix problem. Table 2 compares RL and inference baselines on four tasks, with mean and best over three seeds; Table 1 reports the authors' two new bounds. These are reported results, not independently established results in this repository.

Comparisons have material qualifications. CirclePacking-T uses a 10⁻⁶ validity tolerance; the paper describes shrinking radii when comparing to the strict task. The authors say their corrected third autocorrelation verifier defines a different problem from the AlphaEvolve version. See [§4.1 and Appendix A](https://arxiv.org/html/2511.23473v1#S4.SS1). [§4.3–4.4](https://arxiv.org/html/2511.23473v1#S4.SS3) describes transfer, format-reward, database-size, batching and reward-shaping analyses. Appendix E has detailed results and additional plots. The number of seeds and paper-specific verifiers limit generalization; no independent statistical or mathematical verification has been performed here.

## Coverage and follow-up

The source map is: §1 motivation and claimed results; §2 baseline; §3 method; §4 experiments and ablations; §5 related work; §6 future work; Appendix A task definitions; B implementation parameters and prompts; C baseline database details; D RL limitations; E detailed results. Figures, tables, prompt listings and proofs are not individually audited here. In particular, the HTML and PDF may render equations differently; use the pinned PDF for detailed mathematical verification.

The public [AlphaEvolve paper](https://arxiv.org/abs/2506.13131v1) describes an evaluator-driven evolutionary coding agent. ThetaEvolve's comparisons and its adaptations of OpenEvolve are its authors' characterization, not evidence that either system is functionally equivalent to LibreEvolve. LibreEvolve's `libreevolve/core`, `population`, and `problems` provide relevant interfaces to inspect; their existence does not establish this paper's batching, penalties, reward shaping or training semantics. Optional implementation work belongs to [issue #13](https://github.com/LibreEvolve/libreevolve/issues/13), separate from this research record.


### Comparison with the public code

At public base commit `0c27860f`, [`evolve`](https://github.com/LibreEvolve/libreevolve/blob/0c27860f/libreevolve/core/loop.py#L362) builds mutation prompts and calls a backend inside its proposal loop; the recorded proposal policy is sequential ([generation path](https://github.com/LibreEvolve/libreevolve/blob/0c27860f/libreevolve/core/loop.py#L710-L778)). That differs from the paper's specified B-by-n batched generation; the presence of multiple proposals alone does not establish equivalent batching. [`ProgramDatabase.admit` and `sample`](https://github.com/LibreEvolve/libreevolve/blob/0c27860f/libreevolve/core/database.py#L269) are relevant archive entry and selection points, and [`IslandModel.add`](https://github.com/LibreEvolve/libreevolve/blob/0c27860f/libreevolve/population/islands.py#L77) and [`MAPElites.add`](https://github.com/LibreEvolve/libreevolve/blob/0c27860f/libreevolve/population/map_elites.py#L431) implement population policies. Their presence does not show equivalence to ThetaEvolve's database capacity, duplicate check, or insertion order. [`Problem`](https://github.com/LibreEvolve/libreevolve/blob/0c27860f/libreevolve/problems/loader.py#L30) is a starting point for task and evaluator integration; the paper's five verifier definitions and tolerances remain unverified against this code. Reward shaping, GRPO, checkpoint transfer and matched benchmark behavior have not been established here. The contracts and comparisons in #13 are follow-up work, not completed implementation claims.

Before any reproduction or implementation claim:

1. Pin the authors' repository commit, dependencies, model revisions, hardware and task assets; reconcile each experiment's configuration and budget with Appendix B and Table 8. The public repository's default branch is mutable.
2. Trace parser, duplicate detection, sequential insertion and verifier contracts against the pinned source, including invalid-output and timeout cases. Establish whether its code exactly matches the reported experiments.
3. Independently validate the task evaluators and the strict circle-packing conversion; distinguish corrected and uncorrected autocorrelation objectives. Compare individual seed results with Appendix E, preserving optimization direction and tolerances.
4. Run paired, budget-matched experiments only with authorized compute and retain seeds, prompts, checkpoints, source revision and raw measurements. Independently check the statistical and mathematical conclusions. No such run is claimed here.

The pre-implementation [model-update contract](../../model-update-contract.md) for [#217](https://github.com/LibreEvolve/libreevolve/issues/217) defines the fields a future adapter proposal must declare. It is a validator, not an adapter or experiment.

## Mock duplicate-admission replay

`libreevolve.plugins.theta_admission.replay_admission` is a standalone,
inference-only mock using fictional, pre-scored `Child` records. Give it a
sequence of unique initial identity strings, positive parent and response
counts, and exactly one child for every zero-based `(parent, response)` slot.
It validates the entire batch before replay, then processes slots in
parent-major order regardless of arrival order. The result contains ordered
slot decisions and the resulting identity sequence; inputs are not mutated.

This mock compares exact identity strings. Invalid children are rejected first
and do not reserve their identity. Valid children already in the initial
population are marked `previously_present`; those matching an earlier admitted
child are `duplicate_in_batch`; otherwise they are `admitted`. These choices
are an explicit mock policy, not a claim about upstream equivalence, scores or
penalties. It does not evaluate code, train, normalize rewards, or interact with
`ProgramDatabase`. Upstream semantics and independent review remain open.
