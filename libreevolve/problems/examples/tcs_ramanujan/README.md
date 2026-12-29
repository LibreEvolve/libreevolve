# Cubic Ramanujan graphs (engineering preview)

Construct cubic Ramanujan graphs at the public sizes 10 and 14. The bundled
seed builds the Petersen and Heawood graphs and requires only Python.

```bash
libreevolve init --problem tcs_ramanujan ./ramanujan-task
libreevolve benchmark verify tcs_ramanujan
```

The verifier checks regularity and connectivity, then certifies the Ramanujan
bound by exact arithmetic. The score is the smaller of the two conservative
spectral gap estimates, `3 - max_nontrivial_abs_eigenvalue_upper_bound`.
The receipt includes the rational lower bounds and pins the verifier source.
These are public classical controls, not held-out evidence or a published
research result. Local candidate subprocesses are not a security sandbox.
