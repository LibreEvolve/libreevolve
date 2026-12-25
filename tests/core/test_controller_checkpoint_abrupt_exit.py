"""Hard caps across a real abrupt process exit and one resume (Refs #284).

#624 reserved outstanding work only for brand-new proposals. A disposable
child process (``controller_abrupt_exit_child.py``) ends itself with
``os._exit`` at a boundary that leaves PHYSICAL work unpersisted:

* evaluation: step 5 executed, its result never flushed, pending journal
  ``[(4, result), (5, none)]`` with no slack on ``max_evaluations=8``;
* LLM: ``propose`` was invoked and the process died before it returned, with
  ``max_llm_calls = max_llm_provider_attempts = 1``;
* seeding: the second seed evaluation executed with ``max_evaluations=2``.

The child appends one fsync-ed ledger line per physical invocation. The
parent resumes in-process from the durable checkpoint (validated by
``load_controller_checkpoint``, including the journal consistency checks) and
asserts physical <= cap and charged <= cap. No network or model calls.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.controller_checkpoint import (
    controller_checkpoint_path,
    load_controller_checkpoint,
)
from libreevolve.core.evaluator import EvaluationResult

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller_abrupt_exit_child as child  # noqa: E402


REPO_ROOT = Path(__file__).resolve().parents[2]
CHILD = Path(child.__file__).resolve()


def _params(tmp_path: Path, scenario: str, **overrides) -> dict:
    tmp_path = tmp_path.resolve()
    params = {
        "scenario": scenario,
        "log_dir": str(tmp_path / "logs"),
        "problem_name": f"{scenario}-crashed",
        "ledger": str(tmp_path / f"{scenario}-ledger.jsonl"),
        "seed_count": 2,
        "max_generations": 3,
        "proposals_per_generation": 4,
        "worker_count": 2,
        "max_evaluations": 100,
        "max_llm_calls": 12,
        "max_llm_provider_attempts": 12,
    }
    params.update(overrides)
    params["checkpoint_path"] = str(
        controller_checkpoint_path(Path(params["log_dir"]) / params["problem_name"])
    )
    return params


def _run_child(params: dict) -> list[dict]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT), env["PYTHONPATH"]] if env.get("PYTHONPATH") else [str(REPO_ROOT)]
    )
    completed = subprocess.run(
        [sys.executable, "-B", str(CHILD), json.dumps(params)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == child.ABRUPT_EXIT_CODE, completed.stderr[-4000:]
    ledger = Path(params["ledger"]).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in ledger]


class Counting:
    def __init__(self) -> None:
        self.llm: list[int] = []
        self.evaluations: list[str] = []
        self._lock = threading.Lock()

    def propose(self, parent, step: int) -> CandidateWorkspace:
        self.llm.append(step)
        return child.propose_code(parent.code, step)

    def evaluate(self, workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        with self._lock:
            self.evaluations.append(workspace.code)
        return child.evaluate_code(workspace.code)


def _resume(tmp_path: Path, params: dict):
    checkpoint = load_controller_checkpoint(params["checkpoint_path"])
    counting = Counting()
    config = child.build_config(params["log_dir"], params["problem_name"] + "-resumed", params)
    resumed_path = controller_checkpoint_path(Path(config.log_dir) / config.problem_name)
    controller, budget = child.build_controller(
        config,
        params,
        propose=counting.propose,
        evaluate=counting.evaluate,
        checkpoint_path=resumed_path,
        resume_from=checkpoint,
    )
    report = controller.run()
    final = load_controller_checkpoint(resumed_path)
    return checkpoint, counting, budget, report, final


def _kinds(ledger: list[dict], kind: str) -> list[str]:
    return [entry["label"] for entry in ledger if entry["kind"] == kind]


def test_unflushed_evaluation_is_not_rerun_beyond_the_cap(tmp_path):
    params = _params(tmp_path, "evaluation", max_evaluations=8, exit_at_step=5)
    ledger = _run_child(params)
    physical_before = _kinds(ledger, "evaluation")
    assert len(physical_before) == 8  # two seeds + steps 0..5, step 5 unflushed

    checkpoint, counting, budget, report, final = _resume(tmp_path, params)
    pending = [(item.step, item.result is not None) for item in checkpoint.pending]
    assert pending == [(4, True), (5, False)]

    physical = len(physical_before) + len(counting.evaluations)
    assert physical <= 8, counting.evaluations
    assert budget.evaluations <= 8
    assert not any("# step 5\n" in code for code in counting.evaluations)
    assert report.stop_reason == "max_evaluations"
    assert report.uncertain_evaluations_charged == 1
    # Step 4 (persisted result) was reused and admitted; step 5 stays an open
    # proposal: no fake admission was journaled for it.
    admitted = {e["step"] for e in final.journal if e["kind"] == "admission"}
    assert 4 in admitted and 5 not in admitted
    assert [item.step for item in final.pending] == [5]
    assert final.pending[0].result is None


def test_unreturned_llm_call_is_not_reissued_beyond_the_cap(tmp_path):
    params = _params(
        tmp_path,
        "llm",
        seed_count=1,
        max_llm_calls=1,
        max_llm_provider_attempts=1,
        exit_at_step=0,
    )
    ledger = _run_child(params)
    assert _kinds(ledger, "llm") == ["step 0"]

    checkpoint, counting, budget, report, final = _resume(tmp_path, params)
    physical_llm = len(_kinds(ledger, "llm")) + len(counting.llm)
    assert physical_llm <= 1, counting.llm
    assert budget.llm_calls <= 1
    assert budget.llm_provider_attempts <= 1
    assert report.stop_reason == "max_llm_calls"
    assert report.uncertain_llm_calls_charged == 1
    assert final.pending == ()
    assert not any(e["kind"] == "proposal" for e in final.journal)


def test_uninterrupted_llm_control_invokes_once(tmp_path):
    params = _params(
        tmp_path, "llm-control", seed_count=1, max_llm_calls=1, max_llm_provider_attempts=1
    )
    counting = Counting()
    config = child.build_config(params["log_dir"], params["problem_name"], params)
    controller, budget = child.build_controller(
        config,
        params,
        propose=counting.propose,
        evaluate=counting.evaluate,
        checkpoint_path=params["checkpoint_path"],
    )
    controller.run()
    assert counting.llm == [0]
    assert budget.llm_calls == 1


def test_unflushed_seed_evaluation_is_not_rerun_beyond_the_cap(tmp_path):
    params = _params(tmp_path, "seed", max_evaluations=2, exit_at_seed=1)
    ledger = _run_child(params)
    assert len(_kinds(ledger, "evaluation")) == 2

    _, counting, budget, report, _ = _resume(tmp_path, params)
    physical = len(_kinds(ledger, "evaluation")) + len(counting.evaluations)
    assert physical <= 2, counting.evaluations
    assert budget.evaluations <= 2
    assert counting.llm == []
    assert report.stop_reason == "max_evaluations"


def test_ordinary_resume_with_headroom_finishes_the_run(tmp_path):
    """Lost work is charged, but a resume with headroom still completes."""

    params = _params(
        tmp_path,
        "evaluation-headroom",
        max_evaluations=100,
        max_llm_calls=40,
        max_llm_provider_attempts=40,
        exit_at_step=5,
    )
    params["scenario"] = "evaluation"
    ledger = _run_child(params)

    _, counting, budget, report, final = _resume(tmp_path, params)
    assert report.stop_reason == "max_generations"
    assert report.generations_completed == 3
    assert final.pending == ()
    # The unflushed step 5 ran again, once; the lost attempt is charged too.
    assert sum("# step 5\n" in code for code in counting.evaluations) == 1
    physical = len(_kinds(ledger, "evaluation")) + len(counting.evaluations)
    physical_llm = len(_kinds(ledger, "llm")) + len(counting.llm)
    # Uncertain work is charged at most once and never under-charged: a job
    # dispatched (or a call intended) just before the exit may not have run.
    assert physical <= budget.evaluations <= physical + 2
    assert physical_llm <= budget.llm_calls <= physical_llm + 1


@pytest.mark.parametrize("cap", [3])
def test_default_provider_cap_still_stops_at_three_submissions(tmp_path, cap):
    params = _params(tmp_path, "provider-default", max_llm_provider_attempts=cap)
    counting = Counting()
    config = child.build_config(params["log_dir"], params["problem_name"], params)
    controller, budget = child.build_controller(
        config,
        params,
        propose=counting.propose,
        evaluate=counting.evaluate,
        checkpoint_path=params["checkpoint_path"],
    )
    report = controller.run()
    assert len(counting.llm) == budget.llm_provider_attempts == cap
    assert report.stop_reason == "max_llm_provider_attempts"
