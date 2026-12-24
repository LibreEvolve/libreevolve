# TTT-Discover: source and evidence record

[Learning to Discover at Test Time](https://arxiv.org/abs/2601.16175v2) is a paper by Mert Yuksekgonul, Daniel Koceja, Xinhao Li, Federico Bianchi, Jed McCaleb, Xiaolong Wang, Jan Kautz, Yejin Choi, James Zou, Carlos Guestrin and Yu Sun. It was submitted 22 January 2026; this record refers to version 2, dated 5 February 2026. Its DOI is [10.48550/arXiv.2601.16175](https://doi.org/10.48550/arXiv.2601.16175). The versioned paper record states [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently written record links to the paper; it does not redistribute its text, figures, code or prompts. The paper's license does not establish rights to third-party datasets, models, weights or other materials.

The [version 2 PDF](https://arxiv.org/pdf/2601.16175v2) has 72 pages and was checked locally at 1,286,088 bytes. To compare a downloaded file with the observed SHA-256, place it under the filename shown and run:

```sh
sha256sum -c <<'CHECKSUM'
4656ec28d800002d9a3e3f83a71c7d9032ef5f1873cd953b8808a8391ce06ec7  2601.16175v2.pdf
CHECKSUM
```

A matching digest identifies bytes; it does not verify the scientific claims or confer rights over other artifacts.

## Method and reported evaluation

The paper describes optimizing a language model at test time for a particular discovery problem. Its [§2](https://arxiv.org/html/2601.16175v2#S2) defines the discovery and search setting. In [§3.2](https://arxiv.org/html/2601.16175v2#S3.SS2), the authors combine an adaptive entropic training objective favoring high rewards with a PUCT-inspired rule for reusing promising states. [§3.3](https://arxiv.org/html/2601.16175v2#S3.SS3) describes the reported model, training and sampling setup. These descriptions are of the authors' method, not an implementation or validation of it here.

[§4](https://arxiv.org/html/2601.16175v2#S4) reports applications in mathematics, GPU kernel engineering, algorithm engineering and single-cell analysis. The paper compares against human and AI baselines and discusses baseline constraints; [§4.5](https://arxiv.org/html/2601.16175v2#S4.SS5) reports ablations of training and reuse choices on a kernel task. Those outcomes are author-reported and are not independent evidence of reproduced performance. [§5–6](https://arxiv.org/html/2601.16175v2#S5) discuss related work and future directions. Appendices A–F cover training details, domain-specific material and prompts. Their code and prompts have not been copied or executed here.

## Boundaries and open work

The source identity check is not a page-by-page audit. Tables, figures, equations, appendices and cited sources have not been exhaustively checked. Model, dataset, implementation and third-party rights require separate assessment before reuse. The paper's comparisons and the relationship to AlphaEvolve have not been independently reconciled with its primary source or with this project's implementation. Exact configurations, artifacts, evaluation conditions, permissions and independent repetitions would need separate verification before a reproduction claim. No model, generated code, benchmark or scientific reproduction was run for this record.
