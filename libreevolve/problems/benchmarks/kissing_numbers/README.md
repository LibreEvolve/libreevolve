# Integer kissing configurations

This local engineering-preview benchmark checks the sufficient integral-vector
condition in Lemma 1 of arXiv:2506.13131 Appendix B.11. It accepts dimensions
1 through 32 through `verify(points, dimension)`; `evaluate(code)` calls the
candidate's `solve(11)` and maximizes the verified count. The supplied seed is
the 22-point cross polytope, not a target discovery.

The verifier requires at least two nonzero vectors, each made of Python integer
coordinates, then compares minimum squared pairwise separation with maximum
squared norm using arbitrary-precision arithmetic. It reports both values and
their difference as `margin`; zero is accepted. After that test it reuses the
independent geometry verifier, which checks the angles of the normalized
vectors exactly. The centers `2*x/||x||` touch the central unit sphere and
are separated when their directions are at least 60 degrees apart. There is no
floating-point normalization or angular tolerance.

`verify` returns exact Python integers for all computed measurements.
In `evaluate(code)["outputs"]`, each of `max_squared_norm`,
`min_squared_separation` and `margin` stays numeric through 640 decimal digits.
Larger magnitudes use hexadecimal strings (`0x…` or `-0x…`) to avoid Python's
decimal conversion limit during JSON transport. Decode these strings with
`int(value, 16)`. The evaluator may omit large outputs from saved metadata.

Run the offline checks from the repository root:

```sh
python -m pytest tests/benchmarks/test_kissing_numbers.py --tb=short
```

`evaluate` executes candidate code in its own caller's process and is not a
security sandbox. This local task is not registered as a CLI benchmark and
makes no claim of a new record or paper reproduction.
