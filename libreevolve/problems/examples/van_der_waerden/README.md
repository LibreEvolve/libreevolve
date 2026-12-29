# Van der Waerden colorings (engineering preview)

Color an initial interval of the positive integers without a monochromatic
arithmetic progression of length `k`. For example, `[0, 0, 1, 1, 0, 0, 1, 1]`
works for two colors and `k = 3`. The three scored cases are public:

| Colors | k | Target length | Periodic seed length |
| --- | --- | --- | --- |
| 2 | 4 | 34 | 18 |
| 2 | 5 | 177 | 32 |
| 3 | 3 | 26 | 12 |

`solve(case)` receives a dictionary with integer values for `colors`, `k`
and `target`. Return a nonempty list of at most `target` plain integers in
`range(colors)`, one per position starting at 1. The validator checks every
positive step using integer arithmetic. A bad color, a wrong length or a
single monochromatic progression rejects the entire submission.

The seed repeats blocks of `k-1` identical colors, cycling through all
colors `k-1` times. Maximize `total_length`, the sum of the three lengths
(up to 237). Offline CLI verification requires three valid prefixes and a
total of at least 62, matching the seed. Passing does not imply that the
targets were reached or prove optimality.

```sh
libreevolve init --problem van_der_waerden ./coloring-task
libreevolve benchmark verify van_der_waerden --json
libreevolve benchmark verify van_der_waerden --candidate ./coloring-task/initial_programs/seed.py
```

The verifier runs separately from the candidate, but local subprocesses are
not a security sandbox. There is no held-out evaluation.
