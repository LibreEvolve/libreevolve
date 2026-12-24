"""Validation policy for external commands launched by LibreEvolve.

These checks run on a fully built argument vector immediately before it is
handed to :mod:`subprocess`. They are defense in depth for command
construction: they verify that the launched executable is one we expect and,
for OCI container launches, that the isolation flags the sandbox config asked
for are actually present and that known isolation-weakening flags are absent.

They do not verify what the container runtime does with those flags. A
runtime bug, a misconfigured daemon or a kernel escape is outside what an
argv check can detect.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import PurePath
from typing import Iterable, Mapping, Sequence


class ExternalCommandPolicyError(ValueError):
    """Raised when an external command violates the launch policy."""


@dataclass(frozen=True)
class ExternalCommandPolicy:
    """Allowlist policy for the executable at ``argv[0]``.

    ``allowed_executables`` holds bare executable names (for example
    ``"podman"``). The launched ``argv[0]`` must be an absolute path whose
    file name, with any Windows ``.exe`` suffix removed, is in that set.
    Arguments are passed as a list and never through a shell, so shell
    metacharacters are not interpreted; NUL bytes are still rejected because
    the OS cannot represent them in an argument.
    """

    allowed_executables: frozenset[str]

    def __post_init__(self) -> None:
        if not isinstance(self.allowed_executables, frozenset):
            raise TypeError("allowed_executables must be a frozenset of names")
        if not self.allowed_executables:
            raise ValueError("allowed_executables must not be empty")
        for name in self.allowed_executables:
            if not isinstance(name, str) or not name or "/" in name or "\\" in name:
                raise ValueError(
                    "allowed_executables entries must be bare executable names"
                )

    def validate(self, argv: Sequence[str]) -> tuple[str, ...]:
        """Return ``argv`` as a tuple after checking it, or raise."""
        if isinstance(argv, (str, bytes)):
            raise ExternalCommandPolicyError(
                "argv must be a sequence of arguments, not a single string"
            )
        args = tuple(argv)
        if not args:
            raise ExternalCommandPolicyError("argv must not be empty")
        for index, arg in enumerate(args):
            if not isinstance(arg, str):
                raise ExternalCommandPolicyError(
                    f"argv[{index}] must be a string, got {type(arg).__name__}"
                )
            if "\x00" in arg:
                raise ExternalCommandPolicyError(f"argv[{index}] contains a NUL byte")
        executable = args[0]
        if not os.path.isabs(executable):
            raise ExternalCommandPolicyError(
                "argv[0] must be an absolute executable path resolved before launch"
            )
        name = _executable_name(executable)
        if name not in self.allowed_executables:
            raise ExternalCommandPolicyError(
                f"executable {name!r} is not in the allowed set "
                f"{sorted(self.allowed_executables)}"
            )
        return args


def _executable_name(path: str) -> str:
    name = PurePath(path.replace("\\", "/")).name
    if name.lower().endswith(".exe"):
        name = name[:-4]
    return name


# Option prefixes that weaken or bypass OCI isolation. Any option before the
# image reference that equals one of these, or starts with ``<prefix>=``, is
# rejected. ``--network``/``--net`` are handled separately so that the
# required ``--network=none`` is allowed.
OCI_FORBIDDEN_RUN_OPTIONS: tuple[str, ...] = (
    "--privileged",
    "--cap-add",
    "--device",
    "--pid",
    "--ipc",
    "--uts",
    "--userns",
    "--cgroupns",
    "--volume",
    "-v",
    "--volumes-from",
    "--add-host",
    "--dns",
    "--publish",
    "-p",
    "--publish-all",
    "-P",
    "--security-opt=seccomp=unconfined",
    "--security-opt=apparmor=unconfined",
    "--security-opt=label=disable",
    "--security-opt=label:disable",
    "--gpus",
)


def enforce_oci_run_policy(
    argv: Sequence[str],
    *,
    image: str,
    required_options: Iterable[str],
    allowed_mounts: Mapping[str, bool],
) -> tuple[str, ...]:
    """Check an ``<runtime> run ... IMAGE COMMAND...`` argv before launch.

    ``required_options`` are exact option strings that must appear before the
    image (for example ``"--network=none"``). The only ``--mount`` options
    allowed are bind mounts whose ``dst`` is in ``allowed_mount_targets``;
    a bind mount of any other target is rejected. Returns ``argv`` as a tuple.
    """
    args = tuple(argv)
    if len(args) < 3 or args[1] != "run":
        raise ExternalCommandPolicyError("OCI argv must start with '<runtime> run'")
    try:
        image_index = args.index(image, 2)
    except ValueError:
        raise ExternalCommandPolicyError("OCI argv does not contain the image reference") from None
    options = args[2:image_index]
    for option in options:
        if not option.startswith("-"):
            raise ExternalCommandPolicyError(
                f"unexpected positional argument {option!r} before the image"
            )
    missing = [opt for opt in required_options if opt not in options]
    if missing:
        raise ExternalCommandPolicyError(
            f"OCI argv is missing required isolation options: {missing}"
        )
    for option in options:
        _reject_forbidden_oci_option(option)
    for option in options:
        if option == "--mount" or option.startswith("--mount="):
            _check_mount_option(option, allowed_mounts)
    return args


def _reject_forbidden_oci_option(option: str) -> None:
    for forbidden in OCI_FORBIDDEN_RUN_OPTIONS:
        if option == forbidden or option.startswith(forbidden + "="):
            raise ExternalCommandPolicyError(
                f"OCI option {option!r} weakens container isolation"
            )
    if option in ("--network", "--net"):
        raise ExternalCommandPolicyError(
            "network options must use the '--network=none' form"
        )
    if option.startswith("--network=") or option.startswith("--net="):
        if option.split("=", 1)[1] != "none":
            raise ExternalCommandPolicyError(
                f"OCI option {option!r} enables container networking"
            )


def _check_mount_option(option: str, allowed_mounts: Mapping[str, bool]) -> None:
    if option == "--mount":
        raise ExternalCommandPolicyError("mount options must use the '--mount=' form")
    fields: dict[str, str] = {}
    flags: set[str] = set()
    for part in option[len("--mount="):].split(","):
        if "=" in part:
            key, value = part.split("=", 1)
            fields[key] = value
        else:
            flags.add(part)
    if fields.get("type") != "bind":
        raise ExternalCommandPolicyError(f"only bind mounts are allowed, got {option!r}")
    target = fields.get("dst") or fields.get("target") or fields.get("destination")
    if target not in allowed_mounts:
        raise ExternalCommandPolicyError(
            f"bind mount target {target!r} is not an allowed sandbox mount"
        )
    if fields.get("bind-propagation") not in (None, "rprivate", "private"):
        raise ExternalCommandPolicyError("bind mounts must not propagate to the host")
    readonly = (
        bool(flags & {"readonly", "ro"})
        or fields.get("readonly") == "true"
        or fields.get("ro") == "true"
    )
    if allowed_mounts[target] and not readonly:
        raise ExternalCommandPolicyError(
            f"bind mount target {target!r} must be read-only"
        )


__all__ = [
    "ExternalCommandPolicy",
    "ExternalCommandPolicyError",
    "OCI_FORBIDDEN_RUN_OPTIONS",
    "enforce_oci_run_policy",
]
