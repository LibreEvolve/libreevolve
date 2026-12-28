"""Offline matched-budget abstraction comparison using trusted injected callbacks.

Trials must route every model call and every inner evaluation through the access
object and declare their actual counts. This is an accounting protocol for
cooperative offline fixtures, not isolation or proof against dishonest code.
The harness independently evaluates every returned witness. Allowances apply
per arm and seed; outer verification uses the same evaluation allowance.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping

from libreevolve.problems.abstractions import CandidateAbstraction

MODE_ABSTRACTIONS = {
    "direct_solution": CandidateAbstraction.DIRECT_SOLUTION,
    "constructor_function": CandidateAbstraction.CONSTRUCTOR_FUNCTION,
    "bespoke_search_algorithm": CandidateAbstraction.SEARCH_ALGORITHM,
    "coevolved_solution_and_search": CandidateAbstraction.COEVOLUTION,
}
MODES = tuple(MODE_ABSTRACTIONS)


def _matches_evaluator(result, expected: str) -> bool:
    identity = result.get("evaluator") if isinstance(result, Mapping) else None
    return isinstance(identity, str) and identity == expected


def _well_formed_evaluation(result):
    if not isinstance(result, Mapping) or type(result.get("valid")) is not bool:
        return False
    score = result.get("score")
    return type(score) is int or (type(score) is float and math.isfinite(score))


class TrialAccess:
    """Meter calls before invoking the supplied offline fixtures."""

    def __init__(self, model, evaluator, model_allowance, evaluator_allowance, identity):
        self._model = model
        self._evaluator = evaluator
        self._model_allowance = model_allowance
        self._evaluator_allowance = evaluator_allowance
        self._identity = identity
        self.model_calls = 0
        self.inner_evaluations = 0
        self.outer_evaluations = 0
        self.reasons = set()

    def model(self, prompt):
        if self.model_calls >= self._model_allowance:
            self.reasons.add("budget_exceeded")
            raise RuntimeError("model allowance exhausted")
        self.model_calls += 1
        try:
            return self._model(prompt)
        except LookupError:
            self.reasons.add("missing_trial")
            raise
        except Exception:
            self.reasons.add("trial_failed")
            raise

    def evaluate(self, witness):
        return self._evaluate(witness, outer=False)

    def _evaluate(self, witness, *, outer):
        if self.inner_evaluations + self.outer_evaluations >= self._evaluator_allowance:
            self.reasons.add("budget_exceeded")
            raise RuntimeError("evaluator allowance exhausted")
        if outer:
            self.outer_evaluations += 1
        else:
            self.inner_evaluations += 1
        try:
            result = self._evaluator(witness)
        except LookupError:
            self.reasons.add("missing_trial")
            raise
        except Exception:
            self.reasons.add("trial_failed")
            raise
        try:
            fields = ({key: result.get(key) for key in ("evaluator", "valid", "score")}
                      if isinstance(result, Mapping) else {})
            if not _matches_evaluator(fields, self._identity):
                self.reasons.add("evaluator_identity_mismatch")
            if not _well_formed_evaluation(fields):
                self.reasons.add("malformed_evaluation")
        except Exception:
            self.reasons.add("malformed_evaluation")
            raise
        return fields


def run_abstraction_bias_comparison(*, seeds, task: str, evaluator_identity: str,
                                    model_allowance: int, evaluator_allowance: int,
                                    trial: Callable, model: Callable, evaluator: Callable):
    """Run each mode and seed with shared identities and per-trial allowances.

    ``trial(mode, seed, access)`` returns a mapping with ``witness`` and the
    total ``model_calls`` and inner ``evaluations`` it performed. The evaluator
    returns a string ``evaluator`` identity, boolean ``valid``, and a finite numeric
    ``score`` on every call. Malformed responses make the comparison unavailable,
    even if a later witness check succeeds. Trial-facing evaluations count as
    inner work; only the harness counts witness checks as outer work. Missing
    fixtures raise LookupError. Failed or incomplete trials, invalid witnesses
    and unmatched consumption make the comparison unavailable.
    Only trusted callbacks can guarantee no unreported out-of-band work.
    """
    if (not isinstance(seeds, (tuple, list)) or not seeds
            or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds)):
        raise ValueError("seeds must be a nonempty set of distinct integers")
    seeds = sorted(seeds)
    if any(not isinstance(s, str) or not s.strip() for s in (task, evaluator_identity)):
        raise ValueError("task and evaluator identity are required")
    if any(type(n) is not int or n <= 0 for n in (model_allowance, evaluator_allowance)):
        raise ValueError("allowances must be positive integers")
    if not all(callable(fn) for fn in (trial, model, evaluator)):
        raise ValueError("callbacks must be callable")

    arms = {}
    reasons = set()
    for mode, abstraction in MODE_ABSTRACTIONS.items():
        records = []
        totals = {"model_calls": 0, "inner_evaluations": 0, "outer_evaluations": 0}
        for seed in seeds:
            access = TrialAccess(model, evaluator, model_allowance, evaluator_allowance, evaluator_identity)
            local = access.reasons
            score = None
            try:
                response = trial(mode, seed, access)
                keys = ("witness", "model_calls", "evaluations")
                try:
                    present = set(response) if isinstance(response, Mapping) else set()
                    read_witness = "witness" in present
                except Exception:
                    # A lazy mapping may still support direct witness lookup.
                    local.add("accounting_mismatch")
                    present = set()
                    read_witness = True
                if read_witness:
                    witness = response["witness"]
                try:
                    counts = {key: response[key] for key in keys[1:] if key in present}
                    accounting_ok = (present == set(keys)
                                     and type(counts["model_calls"]) is int
                                     and type(counts["evaluations"]) is int
                                     and counts["model_calls"] == access.model_calls
                                     and counts["evaluations"] == access.inner_evaluations)
                except Exception:
                    accounting_ok = False
                if not accounting_ok:
                    local.add("accounting_mismatch")
                if read_witness:
                    verification = access._evaluate(witness, outer=True)
                    if not _well_formed_evaluation(verification) or verification["valid"] is not True:
                        local.add("invalid_witness")
                    elif _matches_evaluator(verification, evaluator_identity):
                        score = verification["score"]
            except LookupError:
                local.add("missing_trial")
            except Exception:
                local.add("trial_failed")
            counts = {key: getattr(access, key) for key in totals}
            for key, value in counts.items():
                totals[key] += value
            if (access.model_calls != model_allowance
                    or access.inner_evaluations + access.outer_evaluations != evaluator_allowance):
                local.add("budget_not_matched")
            reasons.update(local)
            records.append({"seed": seed, "score": score, "consumption": counts, "reasons": sorted(local)})
        arms[mode] = {"abstraction": abstraction.value, "role": abstraction.role.value,
                      "consumption": totals, "trials": records}
    return {
        "schema": "libreevolve.abstraction_bias_report.v1",
        "task": task, "evaluator": evaluator_identity, "seeds": seeds,
        "allowances": {"model_calls": model_allowance, "evaluations": evaluator_allowance},
        "arms": arms, "status": "not_comparable" if reasons else "comparable",
        "reasons": sorted(reasons),
        "comparison": None if reasons else {mode: [r["score"] for r in arm["trials"]]
                                             for mode, arm in arms.items()},
    }
