"""Shared ``--config`` / ``--backend`` / ``--api-key-env`` click options (#308).

Used by ``run``, ``doctor`` and ``alpha doctor`` so every command that builds
a run config accepts the same profile layering; the merge itself lives in
:mod:`libreevolve.core.config_profiles`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import click

F = TypeVar("F", bound=Callable[..., object])


def config_profile_options(func: F) -> F:
    """Add the profile options; values arrive as ``config_profile``, ``backend``, ``api_key_env``."""

    func = click.option(
        "--api-key-env",
        "api_key_env",
        type=str,
        default=None,
        metavar="NAME",
        help="Environment variable holding the --backend API key (openai/anthropic). "
        "Takes the variable's name, never the key.",
    )(func)
    func = click.option(
        "--backend",
        "backend",
        type=str,
        default=None,
        metavar="TYPE[:MODEL]",
        help="Replace the configured backends with one backend, e.g. codex or "
        "openai:gpt-4.1.",
    )(func)
    func = click.option(
        "--config",
        "config_profile",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        metavar="PROFILE",
        help="YAML config profile layered over the task's config.yaml "
        "(config.yaml < --config < --backend < limit flags).",
    )(func)
    return func
