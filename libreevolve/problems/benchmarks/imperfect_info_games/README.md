# Offline Kuhn poker regret training

The trusted evaluator trains a deterministic two player Kuhn poker policy for
20,000 CFR+ iterations. The editable `initial_programs/seed.py` supplies only
`regret_policy(regrets)`, mapping the two cumulative action regrets at an
information set to two action probabilities. The evaluator owns the game tree,
chance and opponent reach weighting, CFR+ clipping, average strategy, and exact
scoring through `kuhn_poker.score`.

The primary metric is exploitability in chips per deal. It is half the NashConv:
the sum of each player's unilateral best response gain. Its direction is
therefore `both_players_best_response_gain`. The reported score is finite
training progress; passing the fixed 0.025 exploitability threshold does not
certify equilibrium. The uniform policy is available as an evaluator baseline.

Malformed, negative, nonfinite, out-of-range, or non-normalized action
probabilities are rejected before the oracle scores a strategy. This benchmark
covers Kuhn poker only; it does not register a CLI task or use model calls.
