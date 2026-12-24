# Fictional IR receipt validation

`python -m libreevolve.tools.ir_receipt receipt.json` validates a fictional,
inert JSON receipt and prints separate `functional_equal` and `latency_outcome`
results. The exact v1 shape is illustrated by the test fixture. It declares an
IR digest, a toolchain digest, one or more uniquely named cases with reference
and candidate output digests and an equality flag, and two positive integer
nanosecond durations with a faster, slower, or same outcome. Equality and timing
labels must agree with their respective declared values. Duplicate JSON keys,
unknown fields, malformed digests, and inconsistent labels are rejected.
A valid receipt may report functional inequality or slower latency; format
validity is not a success verdict for either outcome.

This is an engineering example, not an implementation of the AlphaEvolve
compiler case. No compiler, generated artifact, raw input, or benchmark is run
or stored. Digests and durations are declarations: the validator cannot prove
artifact identity, detect a consistently rewritten receipt, verify outputs or
measure latency. It does not establish scientific reproduction or real-world
performance. For context see the [versioned source record](research/2506.13131/source.md).
