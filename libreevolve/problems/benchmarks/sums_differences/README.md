# Finite sums and differences (C6)

This offline benchmark asks `solve()` for a list or tuple of 2 to 512 distinct
built-in nonnegative integers, including zero and a positive maximum. Booleans,
floats, duplicates and other containers are rejected. The size limit is checked
before pair enumeration. The seed is a small editable construction.

The independent validator computes `|U+U|`, `|U-U|` and `max(U)` using exact
Python integer arithmetic, then reports the floating-point approximation
`theta = 1 + log(|U-U| / |U+U|) / log(2*max(U)+1)`. The objective is to
maximize theta, matching the Appendix B.6 registry direction. For example,
`[0, 1, 3, 7]` has 10 sums and 13 differences. The maximum size bounds the
quadratic pair enumeration, but integer magnitude and candidate execution
remain subject to available resources and the evaluator timeout. Local execution
is not a security sandbox.

For valid witnesses, `verify()` returns the exact Python integer maximum.
The JSON result from `evaluate()` keeps `outputs.maximum` as an integer for
values with up to 640 decimal digits, Python's smallest configurable nonzero
conversion limit. For larger values, `outputs.maximum` is an object with
`encoding` set to `base64-big-endian` and `value` set to the padded RFC 4648
Base64 encoding of the shortest unsigned big-endian byte sequence for that
integer. In Python, recover the exact maximum from the object with
`int.from_bytes(base64.b64decode(maximum["value"], validate=True), "big")`.
For invalid witnesses, `outputs.maximum` is `null`. The top-level fitness
`theta` is a finite float and is `0.0` for invalid witnesses.

This is a finite witness benchmark, not the asymptotic sequence variant. No
registry promotion, comparison with reported records, or publication claim is
made. See arXiv:2506.13131 Appendix B.6 and arXiv:2506.01896 for context.
