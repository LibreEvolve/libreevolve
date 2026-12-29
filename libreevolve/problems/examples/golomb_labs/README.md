# Golomb rulers and binary sequences (engineering preview)

Scaffold the task and run its seed locally without a model call:

```sh
libreevolve init --problem golomb_labs ./rulers
cd rulers
python3.12 -c 'from pathlib import Path; from validate import evaluate; print(evaluate(Path("initial_programs/seed.py").read_text(encoding="utf-8")))'
```

The seed greedily extends a ruler and uses binary digit parity for the sign
sequence. Improve `solve(kind, size)` in `initial_programs/seed.py`. The
validator executes local Python code; it is not a sandbox.

- `smoke` checks `golomb` orders 4 and 5 and `labs` length 5. Any invalid
  construction stops evaluation. No smoke score contributes to the target score.
- `targets` checks orders 8, 9 and 10 and length 13. All cases are public.
  This toy exercise does not certify optimality or performance on new sizes.

Each ruler of order k needs k(k−1)/2 distinct positive distances no greater
than its length L. Its quality is k(k−1)/(2L), increasing with the exact
objective −L. The task limits L to 10⁹; the library verifier has no such cap.
For length N the validator computes C(d) = sum of s[i] times s[i+d] over
all overlapping pairs, for d = 1 through N−1. Energy E is the sum of C(d)².
Each odd overlap contributes at least one, so floor(N/2)/E is at most one
and proportional to the merit factor N²/(2E).

`quality` averages these ratios with equal weight per case. The validator
uses integer and rational arithmetic until conversion to numeric metrics.
It also reports `total_length` and `merit_factor`, with the individual lengths,
energy and exact merit factor string in `outputs`.
