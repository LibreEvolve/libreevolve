# SIA: source dossier

This is a source audit, not an implementation or scientific reproduction. All numerical results and causal interpretations below are **author reports**, not independently verified results. The comparisons are scoped observations; proposed checks are not completed experiments.

## Identity and scope

Hebbar et al., *SIA: Self Improving AI with Harness & Weight Updates*, [arXiv:2605.27276v2](https://arxiv.org/abs/2605.27276v2), revised 28 May 2026. The audited [v2 HTML](https://arxiv.org/html/2605.27276v2) identifies CC BY-SA 4.0. Summaries here are independently written; the source's license governs the source, and its terms should be checked before reuse. A locally acquired v2 PDF was recorded as 993,538 bytes, SHA-256 `3f75a62487a5fb3fc2db8d06b78e6f6d598fc46b446cdfa9e205c33fb41de265`. This is a byte identifier, not independent authentication. HTML section anchors below refer to that fixed version.

The comparison source is Novikov et al., [*AlphaEvolve: A coding agent for scientific and algorithmic discovery*, arXiv:2506.13131v1](https://arxiv.org/html/2506.13131v1), 16 June 2025, labelled CC BY-NC-ND 4.0. Only independently written observations are included. The local public implementation examined is LibreEvolve at commit `0d38ef9715f5f2989d3b8bb3fb7642945c47bf29`; code links are relative to this record. No private implementation or artifacts are inputs to this dossier.

## Source inventory

| Location in v2 | Coverage |
| --- | --- |
| [Abstract and §1](https://arxiv.org/html/2605.27276v2#S1) | Motivation, two improvement levers, claimed contributions and roadmap. Figure 1 compares initial, harness-only and combined outcomes across three tasks. |
| [§2](https://arxiv.org/html/2605.27276v2#S2) | RQ1 asks whether combined updates exceed harness-only; RQ2 asks what each lever changes. |
| [§3](https://arxiv.org/html/2605.27276v2#S3) | Agent, meta-agent, trajectories and three-phase protocol; symbol table defines state, reward, policy and generation variables. |
| [§4](https://arxiv.org/html/2605.27276v2#S4) | Related harness and training work, infrastructure, and Table 1's author classification of whether systems edit harness or weights. |
| [§5](https://arxiv.org/html/2605.27276v2#S5) | Method, components and harness recurrence. Figure 2 depicts a possible interleaving; Figure 3 depicts architecture and budget termination. |
| [§6](https://arxiv.org/html/2605.27276v2#S6) | Table 2 task setup, baseline and three task accounts. Figures 4–6 compare the three operating points for LawBench, TriMul and denoising respectively. |
| [§7](https://arxiv.org/html/2605.27276v2#S7) | Table 3 ablation, discussion of changes attributed to each lever, and descriptions of candidate training methods. |
| [§8–9](https://arxiv.org/html/2605.27276v2#S8) | Coupled verifier optimization as a limitation; learned selection and finer interleaving as future work. |
| [References](https://arxiv.org/html/2605.27276v2#bib.bib1) | 25 cited works; used for context, not individually audited as independent evidence. |

Substantive inline mathematics is unnumbered in the HTML. [§3.2–3.4](https://arxiv.org/html/2605.27276v2#S3.SS2) defines initial scaffold `A₁ = M(U,R)`, feedback recurrence and symbols; [§5.3](https://arxiv.org/html/2605.27276v2#S5.SS3) makes the trajectory's dependence on current policy explicit. [Table 2](https://arxiv.org/html/2605.27276v2#S6.T2) defines TriMul score as `1500/runtime` and states rank and learning rate. [§7.3](https://arxiv.org/html/2605.27276v2#S7.SS3) describes GAE and clipped PPO, group-normalized GRPO, exponential reward weighting, discounted returns plus KL, best-of-N cloning and DPO. These are descriptions, not complete executable algorithm specifications. Figure 2's example sequence is conceptual, not a record of experimental steps. No appendix appears in the HTML contents; navigation, site controls and bibliography formatting are excluded from scientific interpretation.

## Method and assumptions reported

The Meta-Agent builds an initial scaffold from task specification and references; the Task-Specific Agent executes it; the Feedback-Agent receives scaffold, execution trajectory and metrics and proposes an improvement ([§3.2–3.3](https://arxiv.org/html/2605.27276v2#S3.SS2)). A trajectory includes prompts, responses, tool calls and results, and extracted answers. The described execution environment grants dataset read access and working-directory read/write access. A harness step changes the scaffold while holding weights fixed; a weight step adapts a LoRA adapter while holding the scaffold fixed ([§5.1–5.3](https://arxiv.org/html/2605.27276v2#S5)). This description of a sandbox is a paper claim, not a security property established for LibreEvolve.

The conceptual selector may choose either action after execution, informed by task and reward dynamics; the paper's reported experiments instead start with harness iteration and switch after progress stalls ([§5.1](https://arxiv.org/html/2605.27276v2#S5.SS1), [§6.2](https://arxiv.org/html/2605.27276v2#S6.SS2)). The Meta-Agent and Feedback-Agent use Claude Sonnet 4.6, and the task agent uses gpt-oss-120b or its adapted checkpoint (§5.2). The reported training uses rank-32 LoRA, learning rate 4×10⁻⁵, and H100/Modal infrastructure (§4.3, Table 2). The authors associate PPO with GAE with LawBench, entropic weighting with TriMul, and GRPO with denoising (§6.3, §7.3). The other algorithms in §7.3 are presented as broader observed patterns, not as results on these three tasks.

## Evaluation and reported results

The initial point is the base model through a generated initial scaffold, not a raw-model baseline; SIA-H is the best harness-only point and SIA-W+H adds weight updates after that point ([§6.2](https://arxiv.org/html/2605.27276v2#S6.SS2), [Table 3](https://arxiv.org/html/2605.27276v2#S7.T3)). Values below are from Tables 2–3 and §6.3. They are not independently reproduced.

| Task and metric | Initial | Prior SOTA as reported | SIA-H | SIA-W+H | Setup and reported change |
| --- | ---: | ---: | ---: | ---: | --- |
| LawBench top-1 | 13.5% | 45.0% | 50.0% | 70.1% | 5,332 train / 913 test; 191 classes. Harness iterations use TF-IDF and LinearSVC; subsequent PPO with GAE is associated with improved classification code ([§6.3.1](https://arxiv.org/html/2605.27276v2#S6.SS3.SSS1)). The 70.1–45.0 difference is 25.1 **percentage points**, despite the abstract's percent wording. |
| TriMul reward | 0.105 | 1.292 | 0.120 | 1.475 | Fixed input shape, H100 timing; higher `1500/runtime` is better. §6.3.2 reports 12,483 to 1,017 μs from SIA-H to combined and compares 1,161 μs prior SOTA with 1,017 μs combined. Those imply about 91.9% and 12.4% runtime reductions respectively. |
| MAGIC `mse_norm` | 0.048 | 0.240 | 0.241 | 0.289 | Pancreas scRNA-seq; paper says higher is better. It attributes a nonnegative integer rounding post-processing step to the first weight checkpoint ([§6.3.3](https://arxiv.org/html/2605.27276v2#S6.SS3.SSS3)). |

These are best operating points in a sequential procedure, not a controlled estimate isolating weights from all effects of search budget or stochasticity. The causal explanation that weights acquire knowledge unreachable by any scaffold is the authors' interpretation, not established by the shown comparisons. The paper's own limitation (§8) warns that both optimizers use the same verifier and may co-adapt to it.

## Comparisons with public sources and code

[AlphaEvolve §2](https://arxiv.org/html/2506.13131v1#S2) describes evaluator-guided evolutionary program improvement: task specification, prompt sampling, model-generated code changes, evaluation and population evolution. SIA's harness/weight selector targets a different object: an agent scaffold and adapter rather than only an evolved task program. SIA uses a TriMul task attributed to AlphaEvolve, but a common name does not establish identical evaluator, input, measurement protocol, budgets or statistical comparability. AlphaEvolve's §2.2–2.5 is the relevant public architectural comparison; no equivalence of results is inferred.

At the stated LibreEvolve commit, [README](../../../README.md) describes a bounded, inspectable code-evolution engineering preview. [core/loop.py](../../../libreevolve/core/loop.py) coordinates mutation, evaluator and archive, and [population/map_elites.py](../../../libreevolve/population/map_elites.py) and [population/islands.py](../../../libreevolve/population/islands.py) implement population structures. [core/prompt.py](../../../libreevolve/core/prompt.py) supplies prompt construction and [core/evaluator.py](../../../libreevolve/core/evaluator.py) evaluation. These are useful structural analogues to evaluator feedback and code search, not evidence that the public preview implements SIA's Feedback-Agent selector, task-specific harness evolution, LoRA training or the reported benchmarks. The README's documented model lane and serial bounded workflow differ from the paper's described models and training infrastructure. The code examination supports a scoped comparison, not an exhaustive proof that no other implementation can exist.

## Missing inputs, tensions and proposed checks

- The paper does not provide sufficient exact selector prompts, thresholds, decision logs, random seeds, iteration budgets, checkpoint selection and training configurations to reconstruct the run from the text alone. Obtain the released artifacts and their versions before attempting replication; verify their provenance and license.
- Table 2 calls LawBench's grader held-out; §6.3.1 also describes generated scripts executed against the test split while feedback directs improvement. The text does not establish how repeated selection avoids test leakage. Resolve dataset roles and selection access from execution records before treating this as a clean held-out estimate.
- §4.2 describes reuse of an entropic objective across training steps, whereas §6.3 and §7.3 assign different algorithms to tasks. §7.3 also says a fuller treatment is deferred to v2 although this is v2. Clarify the actual per-run objectives and version history rather than silently choosing one statement.
- `mse_norm` is described as higher-is-better, but the text does not give a complete normalization formula or ground-truth construction. Obtain the scorer, preprocessing, split and data rights. For TriMul obtain input shape, reference implementation, correctness tolerance, timing protocol and hardware configuration. For LawBench obtain exact split, taxonomy and evaluator.
- No uncertainty intervals, repeated-seed distribution, complete search-cost accounting, or matched-compute weight-only baseline is specified in the reported tables. Proposed evaluation: pre-register independent held-out tasks, equalize search and compute budgets, repeat seeds, report per-step trajectories and uncertainty, and test harness-only, weight-only and combined variants. These are proposals, not completed checks.
- Reconcile TriMul score, timing and speedup denominators against raw runs; the tables and narrative use different units and baselines. Check prior-SOTA provenance and comparability separately for each task. Audit the claimed biological invariant against the dataset and scorer rather than assuming the transformation is universally valid.

No model training, benchmark run, live product demonstration or independent scientific reproduction was performed for this dossier. Independent full-source review remains a completion gate.
