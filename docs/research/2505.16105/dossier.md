# Sums and differences of sets: source dossier

Robert Gerbicz, *Sums and differences of sets (improvement over AlphaEvolve)*, [arXiv:2505.16105v1](https://arxiv.org/abs/2505.16105v1), submitted 22 May 2025; four pages; [arXiv DOI](https://doi.org/10.48550/arXiv.2505.16105). The arXiv record lists only v1 as of 14 December 2026. A direct download of the [versioned PDF](https://arxiv.org/pdf/2505.16105v1) on that date had 95,450 bytes and SHA-256 `90d63d13afd7b8e15ceac25a4cef3f6b1c974a12a7893e80bd18e3ef4e16e1e8`. This identifies those bytes; it is not a proof of the paper's claims. The paper itself is not redistributed here.

The [source license](https://arxiv.org/licenses/nonexclusive-distrib/1.0/) grants arXiv a non-exclusive distribution license; it is not a general reuse license. This dossier uses independently written descriptions and public facts. The linked code and exact computed values in the paper's reference 1 have not been audited for identity, availability, or reuse rights. Do not assume the paper's distribution permission covers those artifacts, third-party references, or software.

## Source map and reported method

- [Abstract and section 1](https://arxiv.org/html/2505.16105v1#S1): the paper frames a lower-bound problem for sums and differences of integer sets, reviews a prior construction and motivates restricting vector coordinates.
- [Section 2](https://arxiv.org/html/2505.16105v1#S2): the author describes a coordinate-bounded construction, counting expressions for sum and difference sets, and a bound derived from their sizes and maximum element. The notation around the definition of W and the coordinate indices should be checked against the PDF before formalizing it; the rendered definition and subsequent explanation are not fully consistent.
- Example 2.1 in section 2 gives a small numerical illustration. Theorem 2.2 reports a lower bound of 1.173050. The author describes an approximate search followed by exact integer arithmetic, and names GMP for arithmetic. The large computation and its output have not been independently verified here.
- [References](https://arxiv.org/html/2505.16105v1#bib): the paper cites earlier mathematical work, AlphaEvolve, GMP, and an external location for code and exact values. This dossier does not establish that any implementation is equivalent to AlphaEvolve or that the cited artifacts can be redistributed.

## Evidence boundary

The source identity and digest were checked against a fresh public download. The mathematical argument, numerical results, external artifact, and scientific reproduction remain unverified in this public dossier. The result is an author-reported claim, not evidence that LibreEvolve implements or reproduces it. Independent verification would require resolving the source notation, verifying artifact provenance and rights, and assessing the numerical and mathematical argument; no model, generated code, benchmark, or reproduction was run for this document.

`SHA256SUMS` is a standard checksum manifest for this dossier. From this directory, `sha256sum -c SHA256SUMS` checks its integrity; it does not verify the external PDF or establish scientific correctness.
