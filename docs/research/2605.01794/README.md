# Radar power allocation: research dossier

Zhenkang Hou, Wenqiang Pu, Junkun Yan, Rui Zhou and Hongwei Liu, *Discover Fast Power Allocation Solution for Multi-Target Tracking via AlphaEvolve Evolution*, 3 May 2026, [arXiv:2605.01794v1 abstract](https://arxiv.org/abs/2605.01794v1), [versioned PDF](https://arxiv.org/pdf/2605.01794v1). The supplied arXiv observations identify the license as [arXiv nonexclusive-distrib/1.0](https://arxiv.org/licenses/nonexclusive-distrib/1.0/). This is an independently worded, selective record for the LibreEvolve engineering preview.

## Source identity

The supplied observations report that both versioned and unversioned PDF downloads measured 959,569 bytes and had the SHA-256 digest in [SHA256SUMS](SHA256SUMS). To check a local copy, name it `2605.01794v1.pdf`, place it beside the manifest, and run `sha256sum -c SHA256SUMS` from that directory. A match identifies the bytes against the supplied digest; it does not validate the paper's conclusions. This record relies on the supplied offline observations; no PDF was downloaded or checked locally for this dossier.

## Formulation and method

Equations 4–5 (PDF page 2) pose an allocation across targets: minimize the weighted sum of their position Bayesian Cramér–Rao bounds, with the power assigned across all targets summing to exactly the total available power and each target receiving at least its minimum. The bound concerns estimation performance under the stated model; it is not an observed tracking error.

The abstract describes evolved scores and a separate deterministic allocation step that uses them to produce a feasible power allocation. The source's reported search and allocation should not be taken as an implementation in LibreEvolve.

## Reported results

Figure 3 (PDF page 5) reports these mean relative losses versus the optimum for the authors' evaluation:

| Allocation method | Mean relative loss |
| --- | ---: |
| Uniform | 41.57% |
| High-SNR approximation | 27.61% |
| Proposed | 1.51% |

The abstract and Figure 5 (PDF page 6) claim a speedup of more than a thousandfold. These figures and the speedup are author-reported, scoped to the paper's evaluation, and have not been independently verified here.

## Boundaries

No paper assets or implementation are included. No experiment, benchmark, or scientific replication was performed. The provided source observations do not independently establish the reported results, their generality, or reproduction conditions; a researcher would need to examine the source and assess those conditions separately.
