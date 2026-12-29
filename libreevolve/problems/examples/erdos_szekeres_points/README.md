# Erdős–Szekeres lattice points (engineering preview)

Construct distinct integer points in general position, maximizing their count
while avoiding a specified convex polygon. A candidate `solve(case)` receives
`k` and `empty_only` in a dictionary and returns a nonempty list or tuple of
coordinate pairs. Each pair is a two-element list or tuple; subclasses such
as named tuples are accepted and treated as JSON arrays. Coordinates are
Python integers, not booleans. The public cases forbid any convex pentagon,
any empty convex pentagon, or any convex hexagon, respectively. An empty
pentagon has no other point of the returned configuration strictly inside it.
General position also rules out other points on its boundary.

```sh
libreevolve init --problem erdos_szekeres_points ./lattice-task
libreevolve benchmark verify erdos_szekeres_points
```

The editable seed returns a known eight-point configuration that contains no
convex pentagon, so it is valid on all three cases. The hexagon case can score
larger configurations; 16 is a target, not a shipped result. Coordinates must
lie in `[-10^9, 10^9]`. The verifier uses integer orientation, convex
hulls and a fixed work budget, and checks general position before polygons.
The standalone `verify_points` also supports testing convex quadrilaterals.

Training and the separately staged reference verifier score the mean point
count across the same three public cases. CLI acceptance requires every case
to be valid and the mean to be at least eight. No held-out evaluator or live
search result is supplied. Candidate execution is local, not a security
sandbox.
