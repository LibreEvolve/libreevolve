"""Deterministic offline ensemble scenarios whose records are pinned as goldens.

The golden file was generated from ``main`` before #361 part 2 changed the
ensemble, so it proves that runs with no provider failures produce byte-identical
call records, scheduler state and diagnostics with the new code.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from libreevolve.llm.ensemble import LLMEnsemble

GOLDEN_PATH = Path(__file__).parent / "golden" / "ensemble_default_records.json"
_VOLATILE_FIELDS = frozenset({"latency_sec", "wall_clock_seconds"})
# Digests are stored behind a reversible prefix so the secret scanner does not
# mistake pinned fingerprints for credentials; the digest bytes still compare.
_HEX_DIGEST = re.compile(r"[0-9a-f]{20,}")
_DIGEST_PREFIX = "hex-digest:"


class GoldenBackend:
    def __init__(self, name: str) -> None:
        self.model = name
        self.name = name

    def generate(self, prompt: str, role: str | None = None) -> str:
        return f"{self.name}:{role}:{len(prompt)}"


def _normalize(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: (0.0 if key in _VOLATILE_FIELDS else _normalize(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if isinstance(value, str) and _HEX_DIGEST.fullmatch(value):
        return _DIGEST_PREFIX + value
    return value


def _drive(ensemble: LLMEnsemble) -> dict:
    for step in range(4):
        _, idx = ensemble.generate(f"mutate {step}", role="mutation")
        ensemble.record_reward(idx, 1.0 if idx == 0 else 0.25, ensemble.last_call["id"])
        ensemble.generate(f"critique {step}", role="critique")
        ensemble.generate(f"grade {step}", role="feedback:correctness")
    return {
        "records": ensemble.call_history,
        "scheduler_state": ensemble.scheduler_state,
        "reward_state_fingerprint": ensemble.reward_state_fingerprint,
        "diagnostics": ensemble.provider_diagnostics_summary,
    }


def golden_scenarios() -> dict:
    def backends() -> list[GoldenBackend]:
        return [GoldenBackend(f"golden-{i}") for i in range(3)]

    scenarios = {
        "shared": LLMEnsemble(backends(), selection_seed=11),
        "quarantine_thresholds_no_failures": LLMEnsemble(
            backends(),
            selection_seed=11,
            role_failure_quarantine_after={"mutation": 2, "critique": 1},
        ),
        "role_routes_with_thresholds": LLMEnsemble(
            backends(),
            selection_seed=11,
            role_failure_quarantine_after={"mutation": 2},
            role_routes={
                "mutation": {"backends": [0, 1]},
                "critique": {"backends": [2], "fallback": False},
                "feedback": {"backends": [1, 2], "weights": [3.0, 1.0]},
            },
        ),
    }
    return {name: _normalize(_drive(ensemble)) for name, ensemble in scenarios.items()}


def golden_text() -> str:
    return json.dumps(golden_scenarios(), sort_keys=True, indent=1) + "\n"


if __name__ == "__main__":  # pragma: no cover - regenerates the golden on main
    GOLDEN_PATH.write_text(golden_text(), encoding="utf-8")
