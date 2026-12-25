"""Disposable child process for controller abrupt-exit regressions (Refs #284).

Run as ``python -B controller_abrupt_exit_child.py '<json params>'``. It drives
a ``CheckpointedGenerationController`` with a deterministic in-process LLM and
evaluator, appends one fsync-ed line per PHYSICAL invocation to a ledger file,
and ends itself with ``os._exit`` at the requested boundary, so nothing after
that point is flushed. No network, model or subprocess calls.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import sys
import threading
import time

from libreevolve.core.budget import RunBudget
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.controller_checkpoint import CheckpointedGenerationController
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult

ABRUPT_EXIT_CODE = 37

OBJECTIVE_SCHEMA = {
    "metrics": [
        {"name": "score", "primary": True, "direction": "maximize", "bounds": [0.0, 1.0]}
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}
SEED = 20261224
SEED_VALUES = (11, 42)
RUN_IDENTITY = {"problem": "fictional-controller-abrupt-exit"}


def seeds(count: int) -> list[CandidateWorkspace]:
    return [CandidateWorkspace.from_code(f"x = {value}\n") for value in SEED_VALUES[:count]]


def propose_code(parent_code: str, step: int) -> CandidateWorkspace:
    value = (sum(map(ord, parent_code)) * 31 + step * 17) % 997
    return CandidateWorkspace.from_code(f"x = {value}\n# step {step}\n")


def evaluate_code(code: str) -> EvaluationResult:
    value = int(code.split("=")[1].split()[0])
    score = (value % 100) / 100.0
    return EvaluationResult(
        fitness=score,
        metrics={"score": score},
        is_valid=True,
        stages=[EvaluationStageResult(name="stage1", passed=True, score=score)],
        elapsed_sec=0.0,
    )


def build_config(log_dir: str, name: str, params: dict) -> Config:
    return Config(
        log_dir=log_dir,
        problem_name=name,
        n_islands=2,
        migration_interval=2,
        seed=SEED,
        max_generations=params["max_generations"],
        max_evaluations=params["max_evaluations"],
        max_llm_calls=params["max_llm_calls"],
        max_llm_provider_attempts=params["max_llm_provider_attempts"],
    )


def build_controller(config: Config, params: dict, *, propose, evaluate, checkpoint_path, resume_from=None):
    rng = random.Random(SEED)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA, rng=rng)
    budget = RunBudget.from_config(config)
    controller = CheckpointedGenerationController(
        database=db,
        rng=rng,
        budget=budget,
        propose=propose,
        evaluate=evaluate,
        seeds=seeds(params["seed_count"]),
        checkpoint_path=checkpoint_path,
        max_generations=params["max_generations"],
        proposals_per_generation=params["proposals_per_generation"],
        worker_count=params["worker_count"],
        run_identity=RUN_IDENTITY,
        resume_from=resume_from,
    )
    return controller, budget


class Ledger:
    """Append-only, fsync-ed record of physical invocations."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def record(self, kind: str, label: str) -> None:
        with self._lock, open(self.path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"kind": kind, "label": label}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def _checkpoint_has(path: Path, ready) -> bool:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return ready(record["payload"])


def main() -> None:
    params = json.loads(sys.argv[1])
    scenario = params["scenario"]
    ledger = Ledger(Path(params["ledger"]))
    checkpoint_path = Path(params["checkpoint_path"])
    config = build_config(params["log_dir"], params["problem_name"], params)
    holder: dict = {}
    # Stop both participants at the same durable dispatch. Otherwise the
    # controller can admit the preceding result and replace the checkpoint
    # between the worker's read and os._exit (or even before its read).
    crash = threading.Barrier(2, action=lambda: os._exit(ABRUPT_EXIT_CODE), timeout=30)

    def propose(parent, step: int) -> CandidateWorkspace:
        ledger.record("llm", f"step {step}")
        if scenario == "llm" and step == params["exit_at_step"]:
            # The provider was asked; the process dies before the answer returns.
            os._exit(ABRUPT_EXIT_CODE)
        if scenario == "evaluation" and step == params["exit_at_step"]:
            # Make sure the previous step's result is part of this proposal's checkpoint.
            previous = holder.get(step - 1)
            controller = holder["controller"]
            deadline = time.monotonic() + 30
            while previous not in controller._finished_results:
                if time.monotonic() > deadline:
                    raise RuntimeError("previous evaluation never finished")
                time.sleep(0.005)
        workspace = propose_code(parent.code, step)
        from libreevolve.core.async_coordinator import workspace_digest

        holder[step] = workspace_digest(workspace)
        return workspace

    def evaluate(workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        code = workspace.code
        ledger.record("evaluation", code)
        if scenario == "seed" and code == seeds(2)[params["exit_at_seed"]].code:
            os._exit(ABRUPT_EXIT_CODE)
        if scenario == "evaluation" and f"# step {params['exit_at_step']}\n" in code:
            step = params["exit_at_step"]

            def ready(payload) -> bool:
                pending = {item["step"]: item for item in payload["pending"]}
                return (
                    step in pending
                    and pending[step]["result"] is None
                    and pending.get(step - 1, {}).get("result") is not None
                )

            # The real dispatch writes its checkpoint before submitting work.
            if not _checkpoint_has(checkpoint_path, ready):
                crash.abort()
                raise RuntimeError("missing checkpoint at the requested crash boundary")
            crash.wait()
        return evaluate_code(code)

    controller, _ = build_controller(
        config, params, propose=propose, evaluate=evaluate, checkpoint_path=checkpoint_path
    )
    holder["controller"] = controller
    if scenario == "evaluation":
        dispatch = controller._dispatch

        def dispatch_then_pause(item, coordinator):
            dispatch(item, coordinator)
            if item.step == params["exit_at_step"]:
                crash.wait()

        controller._dispatch = dispatch_then_pause
    controller.run()
    raise SystemExit("child reached the end without its abrupt exit")


if __name__ == "__main__":
    main()
