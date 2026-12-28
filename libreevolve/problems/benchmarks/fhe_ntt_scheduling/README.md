# Modular transform scheduling microbenchmark

This offline CPU benchmark explores tiling a direct NTT matrix calculation.
Edit `initial_programs/seed.py` to choose input-vector and output-register tile
sizes. `validate.evaluate(code)` runs cyclic and negacyclic transforms over
q=97 at N=8 and N=16, checks forward values against a direct modular definition,
checks inverse round trips and checks products against independent polynomial
convolution. Fixed-seed random cases include a monomial product that wraps with
a negative sign modulo X^N + 1. Invalid choices or incorrect outputs score zero.
This small corpus does not prove correctness for other inputs or parameters.

The validator owns the operation execution and cycle accounting. For each
actual row-by-column tile, the assumed matrix unit costs four simulated cycles
per 4-by-4 block, rounded up in both dimensions. Vector accumulation costs one
cycle per four output rows, rounded up, per tile. A tile holds rows times
columns live scalar registers; capacity is 32, and each excess scalar costs two
cycles for a spill and reload. Negacyclic twisting and inverse scaling each
cost one cycle per four values, and pointwise multiplication costs one cycle per
four values. The scored corpus counts two validation transforms and three
product transforms per case and ring type, plus the pointwise multiplication.
The score is the reciprocal of total simulated cycles. Partial tiles use their
actual dimensions. This deliberately simple model omits memory hierarchy,
parallel overlap and many real instruction costs. It does not measure TPU
performance or provide a security assurance. Wall-clock timing is outside this
benchmark's scope.

Candidate code executes locally with the validator's privileges; this is not a
sandbox. Do not evaluate untrusted code in a sensitive environment.
