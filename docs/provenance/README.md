# Evidence traceability (offline prototype)

This small graph format records a chain from a versioned source and locator to an interpretation, a requirement, engineering work and a validation reference. It is independent of any source identity record. A record has a unique lowercase `id`, `kind`, and nonempty `description`. Source records also have an HTTPS `url`, `version`, and `locator`; interpretations have a `classification` of `documented`, `inference`, or `proposed-experiment`. Each interpretation points to a source using `parent`; requirement, work and validation records point to the previous kind in that order. Work and validation records each have a nonempty `reference`. Set `promoted` to true on an interpretation only when at least one complete chain ends in a validation. Unpromoted interpretations need not have downstream records; every record still requires its own fields and parent link. References are identifiers, not proof that an issue or test exists or passes.

An optional top-level `relations` array links two interpretations. Each entry
has `kind` set to `duplicate` or `contradiction`, `left` and `right` set to
interpretation IDs, and a nonblank `disposition` describing how the relationship
is handled. For example:

```json
"relations": [
  {"kind": "duplicate", "left": "interpretation-one",
   "right": "interpretation-two", "disposition": "Retain the clearer account."}
]
```

Both IDs must identify interpretation records. An interpretation cannot link to
itself, and an unordered pair can appear only once for each relation kind.
Relations are validated after records are indexed, so they may refer to records
listed later. Validation errors identify the relation's zero-based array index.
Relations do not add or change evidence paths in the trace output.

Install the development dependencies with `python3 -m pip install -e '.[dev]'` from the repository root. Both commands use `idna` for offline IDNA 2008 hostname validation with nontransitional UTS #46 mapping. The trace preserves the supplied URL, including Unicode or Punycode spelling.

Run `python3 docs/provenance/validate.py docs/provenance/example.json`. Exit 0 means the graph satisfies these structural rules; 1 means validation errors; 2 means an input or usage error. Run the regression tests with `python3 -m unittest discover -s docs/provenance -p 'test_*.py'`. The example is fictional and makes no claim of scientific reproduction.

For actual evidence, start with the public primary source <https://arxiv.org/abs/2506.13131>, pin its version, and supply precise locators. Check source rights before publishing excerpts or other material. Keep documented statements separate from inference and proposed experiments. Record duplicate or contradictory interpretations using `relations` and their dispositions; reconcile public implementation and tests before promotion. Split implementation and validation into independently actionable work records. This validator does not perform that audit, check rights, resolve references, verify claims or establish independent review; those remain outstanding.

To inspect all complete paths, run `python3 docs/provenance/trace.py docs/provenance/example.json`. It first applies the same structural validation, then emits a JSON object with a `paths` array, sorted by source, interpretation, requirement, work and validation IDs. Each path contains the source URL, version and locator, interpretation classification and promotion flag, and work and validation references. Branches appear as separate paths; incomplete unpromoted branches do not appear. An empty array means there are no complete paths. Exit statuses match the validator (0 valid, 1 invalid graph, 2 usage or input error); invalid input produces no report. This offline report follows declared links only: it does not verify sources, references, claims, rights, tests or reproduction.
