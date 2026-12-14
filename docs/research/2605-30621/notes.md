# Harness Updating Is Not Harness Benefit — source dossier

## Source and rights

Minhua Lin and colleagues, [*Harness Updating Is Not Harness Benefit: Disentangling Evolution Capabilities in Self-Evolving LLM Agents*, arXiv:2605.30621v1](https://arxiv.org/abs/2605.30621v1), submitted 28 May 2026; [DOI](https://doi.org/10.48550/arXiv.2605.30621). This dossier addresses v1, not the later v2 listed on the record. The [v1 PDF](https://arxiv.org/pdf/2605.30621v1) is 24 pages and 2,463,998 bytes; its observed SHA-256 is in [SHA256SUMS](SHA256SUMS). The [HTML edition](https://arxiv.org/html/2605.30621v1) provides the section locators below.

The record identifies a [non-exclusive distribution license to arXiv](https://arxiv.org/licenses/nonexclusive-distrib/1.0/license.html); that grant does not establish a general third-party redistribution license. This is an original, attributed synthesis; no paper, figures, tables, code or dataset are redistributed. Rights for companion materials have not been assessed.

## Definitions and study design

The authors distinguish **harness-updating**, evaluated through the average improvement attributable to an evolver across a fixed set of anchor task agents, from **harness-benefit**, estimated as the maximum improvement for a task agent across a fixed set of anchor evolvers. The latter is a maximum over the selected anchors, not a typical gain. Base capability is the initial-harness score. The paper defines pairwise gain relative to that base (§3.3, equations 5–8). The two aggregate metrics answer different questions and are not directly interchangeable.

The paper reports seven model backbones on three benchmarks, with six task-agent backbones and seven evolver backbones. Three models serve as anchor agents or anchor evolvers, according to the analysis. It reports pass rate on SWE-bench Verified, MCP-Atlas and SkillsBench; each task is scored before its evidence enters the subsequent update (§4.1). The authors describe common initial conditions and budgets within each benchmark. This in-situ scoring is relevant when interpreting the notation for the final harness: the reported task-stream scores are not evidence of a separate held-out evaluation of that final harness.

## Author-reported results

- For the selected anchors and benchmarks, the authors report a best-to-worst evolver spread no larger than 3.1 percentage points in mean updating gain, with no single evolver leading every benchmark (§4.2, Fig. 3). This is a bounded comparison within the tested grid, not proof that model choice never matters.
- On SWE-bench Verified, the reported benefit peaks at 19.3 percentage points for Qwen3-235B, compared with 4.4 for Qwen3-32B and 2.6 for Opus 4.6 (§4.3, Table 1). The authors describe the smaller strong-model gain as consistent with a ceiling effect. These are absolute percentage-point gains, not relative percentages, and the maximum-over-anchors selection matters.
- In SkillsBench trajectories, the authors report that relevant harness material was sometimes not loaded and that loading did not ensure adherence (§4.3, Table 2). Adherence and phase-level scores use an LLM judge; they are measured judgments rather than direct proof of a mechanism. The paper reports load and adherence measures with different denominators, so they should not be conflated.

## Limits and evidence status

The study limits its analysis to external harness changes while model weights remain fixed, and acknowledges that the model grid is not exhaustive (§6). Benchmark, task order, model versions, anchor choice, scoring and budgets constrain generalization. The causal explanations offered by the authors merit further study; the observations do not establish that the same allocation choice will improve another application. The authors also discuss persistent incorrect or sensitive updates and the need for oversight (§7).

**Reproduced:** source identity and the locally downloaded v1 PDF checksum only. **Author-reported:** the experimental design, metrics and findings above. **Unknown:** independent replication, companion-material rights, and performance on other systems. No paper experiments, provider calls, generated-code tasks or live workloads were run. No operational procedures or implementation are included.
