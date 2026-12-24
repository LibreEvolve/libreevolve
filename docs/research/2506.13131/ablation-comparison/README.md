# Offline controlled ablation comparison harness

`libreevolve/tools/ablation_comparison.py` runs three ablation arms against the
same toy target, seeds and LLM-call budget, informed by the distinct ablations
described in [AlphaEvolve v1 §4](https://arxiv.org/html/2506.13131v1#S4):

- `context_only`: archive context in the prompt, fixed instruction.
- `meta_prompt_evolution`: no context, instruction selected by UCB1 from a
  small population and rewarded by improvement.
- `loss_only_evolution`: no context, fixed instruction; the prompt shows only
  the parent and its loss. This is the paired reference arm.

A positive control proposes the known optimum and a negative control echoes
the parent. The report is `comparable` only when the inputs are marked
reviewed, the positive control reaches the optimum, the negative control shows
no improvement and every arm used exactly the declared budget. Each report
records input digests, per-call prompt and response digests, the run-local RNG
derivation per seed and budget totals per arm.

Proposals come only from a deterministic mock (`DeterministicMockLLM`) or a
replay fixture such as [`replay.json`](replay.json). No model is contacted, no
paper experiment is run and no result is reproduced. Every report sets
`live_model_verified`, `source_parity_verified` and `experiments_run_live` to
`false`. Scores describe the fixtures, not the value of any arm on real tasks;
the reviewed real inputs and the paired live experiment remain open.

Run offline:

```bash
python -m libreevolve.tools.ablation_comparison docs/research/2506.13131/ablation-comparison/spec.json
python -m libreevolve.tools.ablation_comparison docs/research/2506.13131/ablation-comparison/spec.json --replay docs/research/2506.13131/ablation-comparison/replay.json
```

Exit status is 0 when comparable, 1 when not comparable and 2 for invalid input.
