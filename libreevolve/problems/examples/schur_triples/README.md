# Schur sum-free partitions (engineering preview)

Implement `solve(k)` for `k = 3, 4, 5`. Return `(n, parts)` with exactly `k`
integer classes that partition `1..n`. The verifier requires each integer to
appear once and forbids any class from containing `x`, `y` and `x + y`, even
when `x = y`. Empty classes are permitted and `1 <= n <= 4096`.

```sh
libreevolve init --problem schur_triples ./schur-task
libreevolve benchmark verify schur_triples
libreevolve benchmark verify schur_triples --candidate ./my_solver.py
```

The deterministic first-fit seed builds prefixes of lengths 7, 15 and 31,
respectively. The literature targets 13, 44 and 160 are goals, not acceptance
thresholds. The score is the sum of the three verified lengths; the search
metric normalizes by the target sum of 217. All three cases must be valid for
the reference CLI to accept a candidate. A receipt verifies the supplied
constructions, not their optimality or discovery by the search system.

Return a JSON-serializable witness. Search and reference verification capture
each return before calling `solve` again and run the same exact checker on the
JSON-decoded lists and integers. JSON booleans and floats are not integers for
this check. The CLI stages a pinned copy of the verifier and runs the candidate
in a separate local subprocess. This is not a security sandbox, and there are
no held-out cases.
