# hello_world (quickstart)

Candidate interface: `greet(name: str) -> str`, which must return
`"Hello, {name}!"`. The seed returns `"Hi {name}"`, so it is valid but scores
0.0. It is a smoke-test problem for the end-to-end path, not a benchmark.

`validate.py` defines `evaluate(code: str) -> dict` over five fixed cases (an
empty name and a non-ASCII name among them). It uses no randomness, files or
network, so repeated evaluation is deterministic. A candidate is valid when
`greet` is callable and returns a `str` for every case without raising;
`score` is the fraction of exact matches and `cases_passed` the raw count.
Invalid candidates get zero for both.

The cases are tiny and shown in the task, so there is no held-out split.
Neither the engine's local subprocess nor a direct call is a security sandbox.

Ported from the experimental repository. The validity rule changed: the
experimental validator marked any wrong greeting invalid, so its seed scored as
invalid. Here a wrong but well-formed greeting is valid with partial credit.
