# RHO: public source and evidence record

Wenbo Pan and coauthors, *Evolving Agents in the Dark: Retrospective Harness Optimization via Self-Preference*, [arXiv:2606.05922v2](https://arxiv.org/abs/2606.05922v2), 10 June 2026; [DOI](https://doi.org/10.48550/arXiv.2606.05922). This record concerns v2, not the subsequently revised v3. The [v2 HTML](https://arxiv.org/html/2606.05922v2) states CC BY-NC-SA 4.0; consult the [license](https://creativecommons.org/licenses/by-nc-sa/4.0/) before reuse. This independently written summary does not include the paper, its prompts, code, or data.

## Source identity

The [versioned PDF](https://arxiv.org/pdf/2606.05922v2) retrieved for this record was 1,267,774 bytes. `SHA256SUMS` records its full digest for `sha256sum -c SHA256SUMS` when the independently downloaded PDF is placed alongside it. This checks bytes against the recorded digest, not the identity of an edition or the truth of its claims.

## Authors' account

The authors study improving an agent's harness from past interaction records without labeled validation during optimization. They describe selecting a diverse set of difficult past tasks, examining multiple attempts, and comparing proposed updates using the agent's own preferences ([§3–4](https://arxiv.org/html/2606.05922v2#S3), [§4](https://arxiv.org/html/2606.05922v2#S4)). These are descriptions of the paper, not instructions for deployment. They depend on assumptions about repeatable environments and the usefulness of the agent's judgments; the authors discuss limitations in [§7](https://arxiv.org/html/2606.05922v2#S7).

The authors evaluate software engineering, technical work, and knowledge work tasks ([§5](https://arxiv.org/html/2606.05922v2#S5)). Their abstract reports a SWE-Bench Pro pass rate rising from 59% to 78% after one optimization round, under their setup and without external grading during optimization. This is an author-reported result, not an independently confirmed performance estimate. Results and comparisons depend on the particular tasks, models, budgets and evaluation procedures described in the paper; they should not be generalized to other settings without further evidence.

## Evidence boundaries

- **Verified here:** the downloaded PDF's byte count and SHA-256; the versioned arXiv HTML supplies the title, authors, date and stated license. A matching hash checks the downloaded bytes against this record.
- **Author-reported:** the method, evaluation and result above. No model, generated code, harness, benchmark, or provider was run, and no scientific result was reproduced.
- **Unknown:** whether independent runs would match the reported results, the rights and availability of separately linked artifacts, and whether findings transfer to other tasks. This is a selective source record, not a complete audit of every figure, equation, appendix or claim. Operational prompts and artifacts are deliberately omitted.
