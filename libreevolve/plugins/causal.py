"""CausalEvolve-inspired outcome-factor guidance plugin.

The plugin attributes each evaluated mutation to coarse code "factors" (loop
structure, data types, constants, ...) by scanning the tokens a SEARCH/REPLACE
diff changed, credits the score improvement over the parent baseline to those
factors, and suggests the next factor to explore with a pull-once-then-UCB1
selector. It is prompt guidance only: it never adjusts scores, makes no model
requests and keeps all state in memory with bounded history.

This is not the causal scratchpad described in the CausalEvolve paper
(arXiv 2603.14575); it is a lightweight multi-armed-bandit heuristic inspired
by it.
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import math
import re
from typing import TYPE_CHECKING, Literal, TypedDict

from libreevolve.core.diff import parse_diff_blocks
from libreevolve.plugins.base import PluginBase

if TYPE_CHECKING:
    from libreevolve.population.program import Program

MutationMode = Literal["diff", "full"]
EvidenceStatus = Literal["text", "missing", "non_text"]

# Heuristic patterns for classifying which code dimension a mutation changed.
# Diff mode checks them against tokens that differ between SEARCH and REPLACE.
_FACTOR_PATTERNS: dict[str, re.Pattern[str]] = {
    "loop_structure": re.compile(r"\b(for|while|break|continue|range|enumerate)\b"),
    "data_types": re.compile(
        r"\b(int|float|str|list|dict|set|tuple|bool|bytes|array)\b|\.astype\b"
    ),
    "constants": re.compile(r"\b\d+\.?\d*\b|[\"'][^\"']*[\"']"),
    "helper_functions": re.compile(r"\bdef\s+\w+|\bclass\s+\w+|\blambda\b"),
    "algorithm_choice": re.compile(
        r"\b(import|sorted|\.sort\(|heapq|bisect|itertools"
        r"|collections|functools|math\.|numpy|np\.)\b"
    ),
}
_TOKEN_RE = re.compile(r"\S+")
_RECENT_OUTCOMES_IN_CONTEXT = 5
_SNAPSHOT_BASELINE_SOURCES = frozenset({
    "parent_program", "metadata_baseline", "metadata_parent_score",
    "legacy_previous_history_score", "legacy_zero_initial_baseline",
})


class CausalHistoryEntry(TypedDict):
    factors: list[str]
    delta: float
    score: float
    baseline_score: float
    baseline_source: str
    baseline_parent_id: str | None
    mutation_evidence_status: EvidenceStatus
    mutation_mode: MutationMode


class _Baseline(TypedDict):
    score: float
    source: str
    parent_id: str | None


class CausalPlugin(PluginBase):
    """CausalEvolve-inspired multi-armed-bandit outcome-factor guidance.

    Hooks: ``build_extra_context`` (prompt guidance) and ``on_evaluated``
    (factor attribution; the score is returned unchanged).
    """

    FACTORS: tuple[str, ...] = (
        "loop_structure",
        "data_types",
        "algorithm_choice",
        "constants",
        "helper_functions",
    )

    def __init__(self, history_limit: int = 500) -> None:
        if isinstance(history_limit, bool) or not isinstance(history_limit, int) or history_limit <= 0:
            raise ValueError("history_limit must be a positive integer")
        self._history_limit = history_limit
        self._wins: defaultdict[str, float] = defaultdict(float)
        self._counts: defaultdict[str, int] = defaultdict(int)
        self._total = 0
        self._history: list[CausalHistoryEntry] = []
        self._quarantined_history_entries = 0
        self._dropped_history_entries = 0
        self._malformed_mutation_evidence_entries = 0

    # --- Lifecycle hooks ---------------------------------------------------

    def build_extra_context(self, parent: Program | None, inspirations: list[Program]) -> str:
        self._quarantine_malformed_history()
        self._prune_history()
        if not self._history:
            return ""
        factor = self._ucb1_factor()
        lines = "\n".join(
            f"  - Changed {entry['factors']}: delta={entry['delta']:+.4f}"
            for entry in self._history[-_RECENT_OUTCOMES_IN_CONTEXT:]
        )
        if self._quarantined_history_entries:
            lines += (
                "\n  - Skipped malformed causal history entries: "
                f"{self._quarantined_history_entries}"
            )
        if self._malformed_mutation_evidence_entries:
            lines += (
                "\n  - Skipped malformed mutation evidence records: "
                f"{self._malformed_mutation_evidence_entries}"
            )
        return f"[CAUSAL GUIDANCE]\nMost promising dimension: {factor}\nRecent outcomes:\n{lines}\n"

    def on_evaluated(self, program: Program, score: float) -> float:
        score_value = self._validate_score(score)
        self._quarantine_malformed_history()
        baseline = self._baseline_score(program)
        delta = score_value - baseline["score"]
        diff_text, evidence_status = self._mutation_evidence(program)
        if evidence_status == "non_text":
            self._malformed_mutation_evidence_entries += 1
        mutation_mode = self._mutation_mode(program)
        factors = self._detect_factors(diff_text, mutation_mode=mutation_mode)
        reward = max(0.0, delta) / len(factors)
        for factor in factors:
            self._wins[factor] += reward
            self._counts[factor] += 1
        self._total += 1
        self._history.append(
            {
                "factors": factors,
                "delta": delta,
                "score": score_value,
                "baseline_score": baseline["score"],
                "baseline_source": baseline["source"],
                "baseline_parent_id": baseline["parent_id"],
                "mutation_evidence_status": evidence_status,
                "mutation_mode": mutation_mode,
            }
        )
        self._prune_history()
        return score_value

    def prompt_context_metadata(self) -> dict:
        return {
            "paper_inspiration": "CausalEvolve",
            "strategy_policy": "factor_bandit_prompt_guidance",
            "score_adjusted": False,
            "recent_outcomes_in_context": _RECENT_OUTCOMES_IN_CONTEXT,
        }

    def run_artifacts_metadata(self) -> dict:
        return {
            "plugin": self.__class__.__name__,
            "history_limit": self._history_limit,
            "retained_history_entries": len(self._history),
            "dropped_history_entries": self._dropped_history_entries,
            "quarantined_history_entries": self._quarantined_history_entries,
            "malformed_mutation_evidence_entries": self._malformed_mutation_evidence_entries,
            "total_evaluations": self._total,
            "factor_counts": {factor: self._counts[factor] for factor in self.FACTORS},
            "retention_policy": "most_recent_history_entries",
            "mutation_evidence_policy": "diff_parser_or_full_text_factor_scan",
            "factor_reward_baseline_policy": (
                "parent_program_baseline_when_available_else_legacy_previous_history"
            ),
            "factor_selection_policy": "pull_once_then_ucb1_like",
        }

    def state_snapshot(self) -> dict:
        """Return detached, versioned bandit state without arbitrary evidence text.

        Baseline identifiers are omitted and unrecognized source labels normalized:
        both originate in caller metadata and can contain sensitive text. The
        history limit is part of the state and is restored along with the tail.
        """
        history = []
        for entry in self._history:
            record = {key: deepcopy(entry[key]) for key in (
                "factors", "delta", "score", "baseline_score", "baseline_source",
                "mutation_evidence_status", "mutation_mode",
            )}
            if record["baseline_source"] not in _SNAPSHOT_BASELINE_SOURCES:
                record["baseline_source"] = "metadata_baseline"
            record["baseline_parent_id"] = None
            history.append(record)
        snapshot = {
            "version": 1,
            "history_limit": self._history_limit,
            "factor_rewards": {factor: self._wins.get(factor, 0.0) for factor in self.FACTORS},
            "factor_counts": {factor: self._counts.get(factor, 0) for factor in self.FACTORS},
            "total_evaluations": self._total,
            "history": history,
            "dropped_history_entries": self._dropped_history_entries,
            "quarantined_history_entries": self._quarantined_history_entries,
            "malformed_mutation_evidence_entries": self._malformed_mutation_evidence_entries,
        }
        _validate_snapshot(snapshot, self.FACTORS)
        return snapshot

    def restore_from_snapshot(self, snapshot: object) -> None:
        """Replace state atomically after validating the entire snapshot."""
        _validate_snapshot(snapshot, self.FACTORS)
        state = deepcopy(snapshot)
        self._history_limit = state["history_limit"]
        self._wins = defaultdict(float, state["factor_rewards"])
        self._counts = defaultdict(int, state["factor_counts"])
        self._total = state["total_evaluations"]
        self._history = state["history"]
        self._dropped_history_entries = state["dropped_history_entries"]
        self._quarantined_history_entries = state["quarantined_history_entries"]
        self._malformed_mutation_evidence_entries = state["malformed_mutation_evidence_entries"]

    # --- Attribution helpers -------------------------------------------------

    def _baseline_score(self, program: Program) -> _Baseline:
        metadata = getattr(program, "metadata", {})
        if isinstance(metadata, dict):
            baseline = metadata.get("causal_reward_baseline")
            if isinstance(baseline, dict):
                value = baseline.get("score")
                if _finite_number(value):
                    source = baseline.get("source")
                    parent_id = baseline.get("parent_id")
                    return {
                        "score": float(value),
                        "source": source if isinstance(source, str) and source else "metadata_baseline",
                        "parent_id": parent_id if isinstance(parent_id, str) else None,
                    }
            parent_score = metadata.get("parent_score")
            if _finite_number(parent_score):
                parent_id = getattr(program, "parent_id", None)
                return {
                    "score": float(parent_score),
                    "source": "metadata_parent_score",
                    "parent_id": parent_id if isinstance(parent_id, str) else None,
                }
        if self._history:
            return {
                "score": float(self._history[-1]["score"]),
                "source": "legacy_previous_history_score",
                "parent_id": None,
            }
        return {"score": 0.0, "source": "legacy_zero_initial_baseline", "parent_id": None}

    def _mutation_evidence(self, program: Program) -> tuple[str, EvidenceStatus]:
        metadata = getattr(program, "metadata", {})
        if not isinstance(metadata, dict) or "diff" not in metadata:
            return "", "missing"
        diff_text = metadata.get("diff")
        if isinstance(diff_text, str):
            return diff_text, "text"
        return "", "non_text"

    def _mutation_mode(self, program: Program) -> MutationMode:
        metadata = getattr(program, "metadata", {})
        if isinstance(metadata, dict) and metadata.get("mutation_mode") == "full":
            return "full"
        return "diff"

    def _validate_score(self, score: object) -> float:
        if not _finite_number(score):
            raise ValueError("CausalPlugin score must be a finite number")
        return float(score)  # type: ignore[arg-type]

    def _quarantine_malformed_history(self) -> None:
        valid = [entry for entry in self._history if _valid_history_entry(entry)]
        removed = len(self._history) - len(valid)
        if removed:
            self._history = valid
            self._quarantined_history_entries += removed
            self._prune_history()

    def _prune_history(self) -> None:
        excess = len(self._history) - self._history_limit
        if excess <= 0:
            return
        del self._history[:excess]
        self._dropped_history_entries += excess

    def _detect_factors(self, diff_text: str, mutation_mode: MutationMode = "diff") -> list[str]:
        """Classify which code dimensions a mutation changed.

        Diff-mode evidence compares tokens that differ between SEARCH and
        REPLACE blocks. Full-mode evidence scans the replacement payload
        directly because there is no old/new block boundary. Both fall back to
        the first factor when nothing matches, so every evaluation is credited.
        """
        if mutation_mode == "full":
            return self._detect_factors_in_text(diff_text)
        blocks = parse_diff_blocks(diff_text)
        if not blocks:
            return [self.FACTORS[0]]
        factors: set[str] = set()
        for search, replace in blocks:
            old_tokens = _TOKEN_RE.findall(search)
            new_tokens = _TOKEN_RE.findall(replace)
            old_token_set = set(old_tokens)
            new_token_set = set(new_tokens)
            # Preserve token order so multi-token patterns like "def helper"
            # remain matchable after diff extraction.
            changed_tokens = [tok for tok in new_tokens if tok not in old_token_set]
            changed_tokens.extend(tok for tok in old_tokens if tok not in new_token_set)
            changed = " ".join(changed_tokens)
            for factor, pattern in _FACTOR_PATTERNS.items():
                if pattern.search(changed):
                    factors.add(factor)
        return sorted(factors) if factors else [self.FACTORS[0]]

    def _detect_factors_in_text(self, text: str) -> list[str]:
        factors = [factor for factor, pattern in _FACTOR_PATTERNS.items() if pattern.search(text)]
        return sorted(factors) if factors else [self.FACTORS[0]]

    def _ucb1_factor(self) -> str:
        """Pull each factor once in ``FACTORS`` order, then pick by UCB1 score.

        Ties resolve to the factor that sorts last by name, which keeps the
        choice deterministic for identical state.
        """
        for factor in self.FACTORS:
            if self._counts[factor] == 0:
                return factor
        log_total = math.log(max(self._total, 1))
        scores = [
            (
                self._wins[factor] / max(self._counts[factor], 1)
                + math.sqrt(log_total / max(self._counts[factor], 1)),
                factor,
            )
            for factor in self.FACTORS
        ]
        return max(scores)[1]


def _valid_history_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    if not (
        _finite_number(entry.get("score"))
        and _finite_number(entry.get("delta"))
        and _finite_number(entry.get("baseline_score", 0.0))
    ):
        return False
    factors = entry.get("factors")
    return isinstance(factors, list) and all(isinstance(factor, str) for factor in factors)


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _validate_snapshot(snapshot: object, factors: tuple[str, ...]) -> None:
    """Reject malformed or inconsistent snapshots without changing plugin state."""
    def require(condition: bool) -> None:
        if not condition:
            raise ValueError("Invalid causal snapshot")

    def count(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    keys = {"version", "history_limit", "factor_rewards", "factor_counts", "total_evaluations",
            "history", "dropped_history_entries", "quarantined_history_entries",
            "malformed_mutation_evidence_entries"}
    require(isinstance(snapshot, dict) and set(snapshot) == keys)
    require(type(snapshot["version"]) is int and snapshot["version"] == 1)
    limit = snapshot["history_limit"]
    total = snapshot["total_evaluations"]
    require(count(limit) and limit > 0 and count(total))
    for key in ("dropped_history_entries", "quarantined_history_entries",
                "malformed_mutation_evidence_entries"):
        require(count(snapshot[key]))
    require(snapshot["malformed_mutation_evidence_entries"] <= total)
    counts = snapshot["factor_counts"]
    rewards = snapshot["factor_rewards"]
    require(isinstance(counts, dict) and set(counts) == set(factors))
    require(isinstance(rewards, dict) and set(rewards) == set(factors))
    for factor in factors:
        require(count(counts[factor]) and counts[factor] <= total)
        require(_finite_number(rewards[factor]) and rewards[factor] >= 0)
        require(counts[factor] != 0 or rewards[factor] == 0)
    require(total <= sum(counts.values()) <= total * len(factors))
    history = snapshot["history"]
    require(isinstance(history, list) and len(history) <= limit)
    require(len(history) + snapshot["dropped_history_entries"] <= total)
    entry_keys = {"factors", "delta", "score", "baseline_score", "baseline_source",
                  "baseline_parent_id", "mutation_evidence_status", "mutation_mode"}
    retained_counts = dict.fromkeys(factors, 0)
    for entry in history:
        require(isinstance(entry, dict) and set(entry) == entry_keys)
        names = entry["factors"]
        require(isinstance(names, list) and bool(names))
        require(all(isinstance(name, str) and name in factors for name in names))
        require(len(set(names)) == len(names))
        for name in names:
            retained_counts[name] += 1
        require(all(_finite_number(entry[key]) for key in ("delta", "score", "baseline_score")))
        difference = entry["score"] - entry["baseline_score"]
        require(math.isfinite(difference) and math.isclose(entry["delta"], difference, rel_tol=1e-12, abs_tol=1e-12))
        require(isinstance(entry["baseline_source"], str) and entry["baseline_source"] in _SNAPSHOT_BASELINE_SOURCES)
        require(entry["baseline_parent_id"] is None)
        require(entry["mutation_evidence_status"] in ("text", "missing", "non_text"))
        require(entry["mutation_mode"] in ("diff", "full"))
    require(all(retained_counts[factor] <= counts[factor] for factor in factors))
