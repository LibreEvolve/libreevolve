# AlphaEvolve: source record

Novikov et al., *AlphaEvolve: A coding agent for scientific and algorithmic discovery*, [arXiv:2506.13131v1](https://arxiv.org/abs/2506.13131v1), submitted 16 June 2025; DOI [10.48550/arXiv.2506.13131](https://doi.org/10.48550/arXiv.2506.13131). The arXiv record links a [CC BY-NC-ND 4.0 license](https://creativecommons.org/licenses/by-nc-nd/4.0/). This record uses independently written factual descriptions; it does not grant rights to republish the paper, code or tables.

The [versioned PDF](https://arxiv.org/pdf/2506.13131v1) retrieved on 14 December 2026 was 3,525,996 bytes. The accompanying standard SHA-256 manifest identifies those retrieved bytes; it does not authenticate the publisher or prove that another copy is identical. The PDF is not included. For a local copy named `2506.13131v1.pdf`, `sha256sum -c SHA256SUMS` checks the recorded bytes. Changes in rendering or delivery may change the bytes even when the paper version is unchanged; investigate a mismatch instead of silently changing the pin.

## Initial source map and boundaries

[Sections 1–2](https://arxiv.org/html/2506.13131v1#S2) introduce the problem and system, including task specification, prompting, generation, evaluation, population evolution and distribution. [Section 3](https://arxiv.org/html/2506.13131v1#S3) reports mathematical and computing applications; [section 4](https://arxiv.org/html/2506.13131v1#S4) describes ablations. Sections 5–6 discuss related work and limitations. Appendices contain additional results and details. This is an initial navigation map, not an exhaustive inventory of figures, tables, equations, listings or appendices. Full page-level audit and independent review remain open.

## Source-reported method and results

The authors describe an evolutionary search loop: task-specific evaluation assigns scores, prompts draw from a program database, model-proposed code changes create candidates, and evaluated candidates can enter the population ([§2](https://arxiv.org/html/2506.13131v1#S2), especially §§2.1–2.6). These are descriptions of the publication, not evidence that the public project implements the same system. Evaluator validity and the details of selection and budgets matter to interpreting outcomes.

The authors report a procedure for multiplying two 4-by-4 complex matrices using 48 scalar multiplications ([§3.1](https://arxiv.org/html/2506.13131v1#S3.SS1)). This is a reported construction and upper bound, not a claim that 48 is the minimum. The paper also reports applications in mathematics and computing infrastructure (§3). Neither this record nor the checksum independently verifies any mathematical witness, benchmark, infrastructure outcome or scientific reproduction.

## Remaining work

Inventory each source element with exact locators and exclusions; independently check all substantive claims, assumptions, evaluation protocols and contradictions. Reconcile public implementation and related research without assuming equivalence. Verify source and third-party rights before including any additional material. Track missing data, budgets, seeds and other reproduction inputs as unknown until supported by evidence. No model, generated code, or benchmark was run for this record.
