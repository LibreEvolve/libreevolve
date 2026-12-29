# Zarankiewicz construction (engineering preview)

Implement `solve(m, n, s, t)` to return an `m`-by-`n` binary adjacency matrix
with as many edges as possible and no oriented `K_{s,t}`. For the public
`K_{2,2}`-free cases, the validator counts edges from the matrix and rejects
any pair of columns that shares two rows with ones in both columns.
Malformed matrices, claimed counts and forbidden bicliques earn no score.
A valid score is the total edge count across the two public cases.

The cases are `z(4, 4; 2, 2)` and `z(7, 7; 2, 2)`. Known constructions
with 9 and 21 edges, respectively, provide checks; the latter is the Fano
plane incidence graph. The deterministic seed greedily adds edges in
row-major order and leaves room for improvement. The verifier certifies a
submitted construction, not its optimality.

Use `libreevolve init --problem zarankiewicz` with a new destination for
offline scaffolding and preflight. This is a small public control task with
no held-out cases or live optimization evidence. Candidate evaluation uses
the standard local evaluator; it is not a security sandbox.
