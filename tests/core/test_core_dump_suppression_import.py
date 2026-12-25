"""The POSIX-only core-dump suppression tests must import on every platform.

``tests/core/test_core_dump_suppression.py`` is skipped as a whole on Windows,
but pytest still imports it to collect it.  This test runs everywhere (Windows
included) and also removes the POSIX-only signals, as on Windows, before a
fresh import, so a module-level ``signal.SIGKILL`` cannot creep back in.
"""

from __future__ import annotations

import importlib
import signal
import sys

MODULE = "tests.core.test_core_dump_suppression"


def _fresh_import():
    sys.modules.pop(MODULE, None)
    try:
        return importlib.import_module(MODULE)
    finally:
        sys.modules.pop(MODULE, None)


def test_module_imports_on_this_platform():
    module = _fresh_import()
    assert hasattr(module, "_CPU_KILL_SIGNALS")


def test_module_imports_without_posix_only_signals(monkeypatch):
    for name in ("SIGKILL", "SIGXCPU", "SIGABRT", "SIGSEGV"):
        if hasattr(signal, name):
            monkeypatch.delattr(signal, name)
    module = _fresh_import()
    assert module._CPU_KILL_SIGNALS == set()
    assert module._ABORT_SIGNALS == set()
