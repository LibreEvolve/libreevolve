# ThetaEvolve clipping labels

[ThetaEvolve v1, §4.1, RL Training](https://arxiv.org/html/2511.23473v1#S4.SS1) reports asymmetric clipping with `clip_low = 0.2` and `clip_high = 0.28`. These are the paper authors' reported labels and values, not independently verified training settings or reproduced results. The same section reports truncated importance sampling; this note does not specify its mechanics or how it interacts with clipping.

The accompanying fictional declaration uses different values. Its test compares each named field with an independently declared expected value, including a swapped-field negative case. It illustrates how a transcription check can catch an interchange; it does not validate the paper, an upstream configuration, or training behavior. No model, hardware, provider, optimizer, or training run is involved. The wider research work package remains open in [#217](https://github.com/LibreEvolve/libreevolve/issues/217).
