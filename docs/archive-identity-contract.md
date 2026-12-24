# Fictional archive identity declarations

`validate_archive` accepts a nonempty ordered list of metadata records. Each
record has a globally unique `id`, a `role` (`meta` or `candidate`), a nullable
`parent_id`, an `identity_sha256` and a nullable `promotion` declaration.
Parents must precede children and have the same role. The digest covers the
canonical JSON of `id`, `role` and `parent_id` (sorted keys, compact separators,
UTF-8). Promotion declarations identify the same subject and digest and name
an evidence ID. The test fixture constructs an example with a meta root, a
candidate root and a promoted meta child.

These are fictional assertions, not proof of an evaluation or authorization.
The digest detects inconsistent metadata against a supplied digest; it does
not authenticate the author or prevent coordinated rewriting. This contract
does not store an archive, perform promotions, isolate evaluation data, run
prompts or establish scientific reproduction.
