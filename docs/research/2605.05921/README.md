# Intentmaking and sensemaking: public-source dossier

## Source and scope

Alex Bäuerle, Adam Connors, Alexander Novikov, Adam Zsolt Wagner, Ngân Vũ,
Fernanda Viegas, Martin Wattenberg and Lucas Dixon, *Intentmaking and
Sensemaking: Human Interaction with AI-Guided Mathematical Discovery*,
[arXiv:2605.05921v2](https://arxiv.org/abs/2605.05921v2), submitted 7 May
2026, revised 6 November 2026. The [versioned HTML](https://arxiv.org/html/2605.05921v2)
is the source for the section links below; its displayed title differs from the
arXiv record. The arXiv record identifies the article's license as
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This dossier is an
original summary; it includes neither the paper nor its figures or data.
Version-specific claims below refer to v2, not an assertion about v1.

## What the paper reports

- [Section 3](https://arxiv.org/html/2605.05921v2#S3) describes a problem
  statement, initial program and evaluation function as the three experiment
  artifacts. The evaluator is not modified by AlphaEvolve during search. The
  authors distinguish an inner candidate-search loop from the human outer loop.
- [Section 3.1](https://arxiv.org/html/2605.05921v2#S3.SS1) defines
  intentmaking as iterative formulation and revision of goals while learning
  the system's behavior. Its configuration assistant proposes editable
  artifacts; a test stage and critique help identify flaws before a full run.
  The paper does not establish that these tools eliminate flaws.
- [Section 3.2 and figures 1 and 4](https://arxiv.org/html/2605.05921v2#S3.SS2)
  describe sensemaking views: operational counts, score trajectories, a
  candidate tree, a sortable table and summaries. Different views support
  different inspection tasks; a high score alone is not an explanation.
- [Section 4](https://arxiv.org/html/2605.05921v2#S4) reports nine months of
  internal co-design followed by a three-month external study with 11 academic
  mathematicians. Onboarding and a shared support channel were available.
  Interviews and channel discussions were independently coded by two
  researchers; telemetry contextualized themes. The paper reports over 2,300
  experiments. This is an observational, supported study, not a controlled
  comparison proving a causal effect of the interface.
- [Section 5](https://arxiv.org/html/2605.05921v2#S5) reports iterative
  exploration and inspection, including reward hacks that persisted despite
  critique. Participants also described difficulty distinguishing variants and
  unwanted broad edits. [Figure 5](https://arxiv.org/html/2605.05921v2#S5.F5)
  illustrates one participant's experiments on one problem, not the whole
  population. [Section 6](https://arxiv.org/html/2605.05921v2#S6) develops
  design considerations; these are the authors' proposals, not independently
  validated improvements.

## Limits and open questions

[Section 7](https://arxiv.org/html/2605.05921v2#S7) limits generalization from
one system and mathematics, notes limited evidence for several first-cut
features, and reports that participants did not face strict financial or quota
limits. Summaries may hide significant details. The paper does not establish
which interface element caused any outcome, how behavior changes under a tight
budget, or whether its results transfer to LibreEvolve's bounded bin-packing
preview. Whether an automatically generated summary is faithful in a particular
run remains an empirical question. No scientific reproduction is claimed here.

## Possible implications for LibreEvolve (inference, not implemented)

LibreEvolve's [saved artifact documentation](../../run-artifacts.md) and
[result guide](../../results.md) describe local run evidence. A future design
could make configuration versions and their differences easy to inspect,
separate discussion from edits, and let readers navigate from a summary to
underlying candidate and evaluation evidence. These ideas would need their own
requirements, privacy review and user evaluation; the study does not demonstrate
that LibreEvolve already has AlphaEvolve's interface or achieves its outcomes.
The [documentation index](../../README.md) and
[development checks](../../development.md) are the repository's documentation
entry points; this file is a standalone per-paper record, not a runtime feature.
