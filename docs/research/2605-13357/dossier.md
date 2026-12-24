# AI Harness Engineering: source and evidence dossier

Hailin Zhong and Shengxin Zhu, *AI Harness Engineering: A Runtime Substrate for Foundation-Model Software Agents*, arXiv:2605.13357v1, 13 May 2026. [Abstract and version history](https://arxiv.org/abs/2605.13357v1); [full text](https://arxiv.org/html/2605.13357v1); [DOI](https://doi.org/10.48550/arXiv.2605.13357). The 16-page paper is licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written summary paraphrases the source; it does not redistribute figures or source code. The paper's license does not establish rights to third-party artifacts.

The pinned v1 PDF examined for this record is 263,956 bytes, SHA-256 `a1e2d7ce307c662411ca6bd5f833d7dae7f122ce6ef1ddd6d2370e82575b2fb9`. The claims below are attributed to the authors. No paper experiment, agent episode, model call, or empirical reproduction was performed for this dossier.

## Source map

| Source | Content |
| --- | --- |
| [Introduction](https://arxiv.org/html/2605.13357v1#Sx1) and [runtime view](https://arxiv.org/html/2605.13357v1#Sx2), Figure 1 | System framing, conceptual capability expression, intervention rate, failure taxonomy. |
| [Harness definition](https://arxiv.org/html/2605.13357v1#Sx3), Tables 1–2 | Eleven responsibilities, five principles and managed resources. |
| [Harness ladder](https://arxiv.org/html/2605.13357v1#Sx4), Figure 2 and Table 3 | Four levels, visibility matrix and controlled-comparison requirements. |
| [Trace-based evaluation](https://arxiv.org/html/2605.13357v1#Sx5), Figure 3 and Table 4 | Episode definition, evidence streams, outcomes and metrics. |
| [Illustrative case](https://arxiv.org/html/2605.13357v1#Sx6), Figure 4 and Table 5 | One controlled validation task, reported outcomes and verification workflow. |
| [Implications](https://arxiv.org/html/2605.13357v1#Sx7), [outlook](https://arxiv.org/html/2605.13357v1#Sx8), [methods](https://arxiv.org/html/2605.13357v1#Sx9), [references](https://arxiv.org/html/2605.13357v1#bib) | Interpretation, limits and related literature. |

The map identifies the paper's figures and tables; it does not reproduce or independently audit their graphics. External references and any third-party software or data are not audited here.

## Model and components

The authors frame engineering capability as a function of model capability, harness capability, environment capability and task distribution. This is a conceptual expression, not a fitted predictive equation. They define missing-harness human intervention rate as the number of such interventions divided by the number of episodes; its interpretation depends on consistent attribution of interventions ([runtime view](https://arxiv.org/html/2605.13357v1#Sx2)).

[Table 1](https://arxiv.org/html/2605.13357v1#Sx3.T1) lists task interface, context manager, tool registry, project memory, task state, observability, failure attribution, verification protocol, permission boundary, entropy auditor and intervention logger. The authors' five principles call for explicit resources, traceable mediation, requirement-level verification, attribution before recovery, and maintenance awareness. These are proposed responsibilities and design principles, not evidence that a particular implementation satisfies them.

## Ladder and evaluation

The [ladder](https://arxiv.org/html/2605.13357v1#Sx4) progressively exposes support: H0 gives the task and repository; H1 adds tool and test-command guidance; H2 adds project memory, task state and context selection; H3 adds deterministic checks, failure attribution and verification guidance. The proposed comparison holds task, initial repository state and model fixed, controls visibility, and withholds evaluator notes. This is the authors' experimental design, not an independently verified implementation.

The [evaluation protocol](https://arxiv.org/html/2605.13357v1#Sx5) defines an episode by its model, level, initial state, task, visible artifacts, allowed tools, intervention policy, verification and outcome rule. It records action, tool, context and verification traces, failure attribution, intervention, entropy and outcome records. The five outcomes distinguish autonomous verified success, assisted verified success, unverified success, failure and unsafe or invalid behavior. Proposed metrics include autonomous verified success rate and intervention rate; population-level estimates require an appropriate set of episodes, not a single example.

## Reported illustrative case and limitations

In [§6 and Table 5](https://arxiv.org/html/2605.13357v1#Sx6.T5), the authors describe one run per level on a small login-validation task. They report a working patch at all levels, classify H0 and H3 as autonomous verified success and H1 and H2 as unverified success, and describe richer evidence at H3. H1–H3 record a full-regression timeout. These are author-reported outcomes; the paper explicitly characterizes the case as illustrative rather than a basis for population-level comparison. There is an apparent tension: Table 5 labels H0 autonomous verified success while listing evaluator-side checks, whereas the outcome taxonomy and methods require agent-produced or protocol-linked verification, and lower levels lack their own structured verification protocol. The paper does not resolve this tension clearly; the H0 label should not be taken as evidence of H3-style verification.

In this dossier's assessment, the [single-task design](https://arxiv.org/html/2605.13357v1#Sx6) limits generalization; the authors' [outlook](https://arxiv.org/html/2605.13357v1#Sx8) calls for further work. A future independent study would need the exact repository and initial revision, task and visible artifacts, model identity and settings, intervention policy, test environment, trace records, evaluator rules, repeated runs and uncertainty estimates. Rights and availability of each external artifact must be checked independently. The paper alone does not establish that its proposed framework improves outcomes across projects or models.

The paper concerns runtime support and evidence for software agents; it does not establish equivalence with LibreEvolve's optimization loop or with any other paper. A comparison would require separately pinned primary sources and an explicit claim-by-claim mapping. This record makes no implementation or reproduction claim.
