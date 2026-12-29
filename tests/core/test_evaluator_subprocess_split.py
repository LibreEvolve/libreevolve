"""Import compatibility for the evaluator's local subprocess helpers."""

from pathlib import Path
import subprocess
import sys

import pytest

from libreevolve.core import evaluator, evaluator_subprocess


@pytest.mark.parametrize("first", ["evaluator_subprocess", "evaluator"])
def test_fresh_import_in_either_order(first):
    script = """
import importlib, sys
sys.path.insert(0, sys.argv[1])
first = sys.argv[2]
importlib.import_module('libreevolve.core.' + first)
if first == 'evaluator_subprocess':
    assert 'libreevolve.core.evaluator' not in sys.modules
from libreevolve.core import evaluator, evaluator_subprocess
assert evaluator._validator_env is evaluator_subprocess._validator_env
"""
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(Path(__file__).resolve().parents[2]), first],
        check=True,
        timeout=30,
    )


def test_evaluator_reexports_subprocess_definitions():
    names = (
        "_RUNNER", "_EMBEDDED_EVALUATE_RUNNER", "_PREFLIGHT_RUNNER",
        "_WINDOWS_VALIDATOR_BOOTSTRAP", "_RUNNER_NO_COREDUMP_IF_CPU_LIMITED",
        "_RUNNER_TRUSTED_PATH_PROLOGUE", "_RUNNER_WORKSPACE_PATH_HELPER",
        "_RUNNER_RESULT_PATH_PLACEHOLDER", "_DEFAULT_VALIDATOR_ENV_NAMES",
        "_validator_env", "_validator_env_metadata", "_find_env",
        "_terminate_process_tree", "_reported_taskkill_child_pids",
        "_terminate_windows_reported_pids", "_terminate_windows_pid",
        "_assign_windows_kill_job", "_close_windows_job", "_drain_windows_job",
        "_query_windows_job_usage", "_bounded_cleanup_output", "_bounded_cleanup_error",
        "_redact_secrets", "_bounded_diagnostic_stream", "_truncate_diagnostic_text",
        "_TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS", "_PROCESS_TERMINATE",
        "_WINDOWS_100NS_PER_SEC", "_WINDOWS_ERROR_NOT_ENOUGH_QUOTA",
        "_WINDOWS_JOB_DRAIN_TIMEOUT_SEC", "_WINDOWS_JOB_DRAIN_POLL_SEC",
        "_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE", "_JOB_OBJECT_LIMIT_JOB_TIME",
        "_JOB_OBJECT_LIMIT_JOB_MEMORY", "_JobObjectExtendedLimitInformation",
        "_JobObjectBasicAccountingInformation", "_IO_COUNTERS",
        "_JOBOBJECT_BASIC_ACCOUNTING_INFORMATION", "_JOBOBJECT_BASIC_LIMIT_INFORMATION",
        "_JOBOBJECT_EXTENDED_LIMIT_INFORMATION",
    )
    for name in names:
        definition = getattr(evaluator_subprocess, name)
        assert getattr(evaluator, name) is definition, name
        if callable(definition):
            assert definition.__module__ == evaluator_subprocess.__name__, name
