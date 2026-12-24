# Sums and differences of sets: source dossier

Fan Zheng, *Sums and differences of sets: a further improvement over AlphaEvolve*, [arXiv:2506.01896v1](https://arxiv.org/abs/2506.01896v1), submitted 2 June 2025, 11 pages. DOI: [10.48550/arXiv.2506.01896](https://doi.org/10.48550/arXiv.2506.01896). The arXiv record and HTML identify the license as [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). This independently authored description refers to the author's work; it does not reproduce the paper or its code.

## Source integrity

The [versioned PDF](https://arxiv.org/pdf/2506.01896v1) downloaded on 14 December 2026 was 302,966 bytes. The adjacent [standard SHA-256 manifest](2506.01896v1.pdf.sha256) records that download. For a local copy named `2506.01896v1.pdf`, `sha256sum -c 2506.01896v1.pdf.sha256` checks whether its bytes match this observation. A match establishes byte identity, not mathematical correctness or authenticity independent of the download source. The PDF itself is not stored here.

## Source map and reported claims

- [Introduction, §1](https://arxiv.org/html/2506.01896v1#S1): formulates the sumset/difference-set exponent problem, discusses earlier bounds, and introduces bounded-coordinate integer vectors.
- [§2](https://arxiv.org/html/2506.01896v1#S2): develops large-deviation estimates for counts of these vectors, including two lemmas.
- [§3](https://arxiv.org/html/2506.01896v1#S3): maps vectors to integers and combines asymptotic bounds with numerical optimization. Theorem 1 states a lower bound of 1.173077; Table 1 presents the author's numerical results for several parameter values and tolerances.
- [§4](https://arxiv.org/html/2506.01896v1#S4): gives MATLAB listings for the numerical calculation. The references identify earlier constructions and the AlphaEvolve paper.

The author reports a limiting construction and a numerical bound. The paper describes a mathematical construction and optimization, not a demonstrated LibreEvolve implementation or an independently verified claim about AlphaEvolve's internal method.

## Verification boundaries

The bibliographic facts and section descriptions above were checked against the public v1 record and HTML. No MATLAB listing was executed and no numerical or asymptotic result was independently reproduced. The HTML rendering and PDF bytes are distinct representations; the checksum does not validate the HTML rendering or prove equivalence between them. A full mathematical audit, numerical verification, and resolution of source notation or transcription concerns remain open. Nothing here establishes product behavior or scientific reproduction.
