"""Digest-pinned rootless OCI (Podman/Docker) candidate runner.

This module builds and launches ``podman run`` / ``docker run`` commands for
untrusted candidate code. The runner asks the runtime for:

* no network (``--network=none``),
* a read-only root filesystem (``--read-only``) with a bounded tmpfs scratch
  mount,
* cgroup memory (no extra swap), CPU and PID limits,
* all Linux capabilities dropped and ``no-new-privileges``,
* a non-root user inside the container,
* ``--pull=never``, so only a locally present image is used, and
* when ``strict_image_digest`` is set (the default), an image reference
  pinned to an immutable ``@sha256:`` digest.

It also requires a rootless runtime by default (Podman rootless mode or
Docker's rootless daemon), probed through ``<runtime> info``.

Boundaries, stated plainly: these are the options the runner *passes*; the
argv is checked against :mod:`libreevolve.core.oci_command_policy`
before launch, but enforcement is done by the container runtime and kernel,
which this module does not verify. Nothing here has been audited as a
security sandbox. If no runtime is found, or the rootless probe fails, the
runner fails closed with :class:`OciRuntimeUnavailableError` instead of
falling back to a host subprocess.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence
from uuid import uuid4

from libreevolve.core.oci_command_policy import (
    OciCommandPolicy,
    enforce_oci_run_policy,
)

OCI_SANDBOX_SCHEMA = "libreevolve.oci_sandbox_boundary.v1"
SUPPORTED_OCI_RUNTIMES: tuple[str, ...] = ("podman", "docker")
CONTAINER_WORKSPACE_PATH = "/workspace"
_PROBE_TIMEOUT_SEC = 10.0
_CLEANUP_TIMEOUT_SEC = 15.0
_MAX_SECCOMP_PROFILE_BYTES = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
# Distribution reference grammar, simplified: optional registry host[:port],
# lowercase path components, optional tag, optional sha256 digest.
_IMAGE_RE = re.compile(
    r"^"
    r"(?:(?P<registry>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]+)?)/)?"
    r"(?P<path>[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
    r"(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*)"
    r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?"
    r"$"
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_USER_RE = re.compile(r"^[0-9]+(?::[0-9]+)?$")
_CONTAINER_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]*$")


class OciSandboxError(RuntimeError):
    """Base error for OCI sandbox configuration and launch failures."""


class OciImageReferenceError(OciSandboxError, ValueError):
    """Raised when an image reference is malformed or not digest-pinned."""


class OciRuntimeUnavailableError(OciSandboxError):
    """Raised when no usable (rootless) container runtime is available."""


def validate_image_reference(image: str, *, strict_image_digest: bool = True) -> str:
    """Return ``image`` if it is a valid reference, else raise.

    With ``strict_image_digest`` the reference must end in
    ``@sha256:<64 lowercase hex>``; a tag alone (for example ``python:3.12``)
    is mutable and is rejected.
    """
    if not isinstance(image, str) or not image:
        raise OciImageReferenceError("image must be a non-empty string")
    if image.startswith("-") or any(ch.isspace() for ch in image):
        raise OciImageReferenceError(f"invalid image reference {image!r}")
    match = _IMAGE_RE.match(image)
    if match is None:
        if "@" in image and not _DIGEST_RE.search(image):
            raise OciImageReferenceError(
                f"image digest must be sha256 with 64 lowercase hex chars: {image!r}"
            )
        raise OciImageReferenceError(f"invalid image reference {image!r}")
    if strict_image_digest and match.group("digest") is None:
        raise OciImageReferenceError(
            f"image {image!r} is not pinned; strict_image_digest requires "
            "a reference ending in '@sha256:<digest>'"
        )
    return image


def image_is_digest_pinned(image: str) -> bool:
    match = _IMAGE_RE.match(image) if isinstance(image, str) else None
    return bool(match and match.group("digest"))


def _require_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True)
class OciSandboxConfig:
    """Isolation settings for one OCI candidate runner.

    ``cpu_quota`` is a number of CPUs passed as ``--cpus`` (CFS quota).
    Core and optional open-file limits set equal soft and hard ulimits.
    ``tmpfs_noexec`` defaults to True; set it False for compiled-language
    candidates that must build and run binaries in the scratch mount.
    """

    image: str
    runtime: str | None = None
    strict_image_digest: bool = True
    require_rootless: bool = True
    memory_limit_mb: int = 512
    cpu_quota: float = 1.0
    pids_limit: int = 64
    tmpfs_path: str = "/tmp"
    tmpfs_size_mb: int = 64
    tmpfs_noexec: bool = True
    user: str = "65534:65534"
    workspace_writable: bool = False
    env: tuple[tuple[str, str], ...] = ()
    ulimit_core: int = 0
    ulimit_nofile: int | None = None
    seccomp_profile: str | None = None
    seccomp_profile_sha256: str | None = None

    def __post_init__(self) -> None:
        validate_image_reference(self.image, strict_image_digest=self.strict_image_digest)
        if self.runtime is not None and self.runtime not in SUPPORTED_OCI_RUNTIMES:
            raise ValueError(
                f"runtime must be one of {list(SUPPORTED_OCI_RUNTIMES)} or None"
            )
        for name in ("strict_image_digest", "require_rootless", "tmpfs_noexec", "workspace_writable"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean")
        _require_positive_int("memory_limit_mb", self.memory_limit_mb)
        _require_positive_int("pids_limit", self.pids_limit)
        if (
            isinstance(self.ulimit_core, bool)
            or not isinstance(self.ulimit_core, int)
            or self.ulimit_core < 0
        ):
            raise ValueError("ulimit_core must be a non-negative integer")
        if self.ulimit_nofile is not None:
            _require_positive_int("ulimit_nofile", self.ulimit_nofile)
        if (self.seccomp_profile is None) != (self.seccomp_profile_sha256 is None):
            raise ValueError(
                "seccomp_profile and seccomp_profile_sha256 must be set together"
            )
        if self.seccomp_profile is not None:
            if not isinstance(self.seccomp_profile, str) or not self.seccomp_profile:
                raise ValueError("seccomp_profile must be a non-empty local path")
            if not isinstance(self.seccomp_profile_sha256, str) or not _SHA256_RE.fullmatch(
                self.seccomp_profile_sha256
            ):
                raise ValueError(
                    "seccomp_profile_sha256 must be 64 lowercase hexadecimal characters"
                )
        _require_positive_int("tmpfs_size_mb", self.tmpfs_size_mb)
        if (
            isinstance(self.cpu_quota, bool)
            or not isinstance(self.cpu_quota, (int, float))
            or not (0 < float(self.cpu_quota) < float("inf"))
        ):
            raise ValueError("cpu_quota must be a positive finite number of CPUs")
        if not _CONTAINER_PATH_RE.match(self.tmpfs_path) or self.tmpfs_path in (
            "/",
            CONTAINER_WORKSPACE_PATH,
        ):
            raise ValueError(
                "tmpfs_path must be an absolute container path other than / and /workspace"
            )
        if not isinstance(self.user, str) or not _USER_RE.match(self.user):
            raise ValueError("user must be numeric 'uid' or 'uid:gid'")
        if self.user.split(":", 1)[0] == "0":
            raise ValueError("user must not be root (uid 0) inside the container")
        if not isinstance(self.env, tuple):
            raise ValueError("env must be a tuple of (name, value) pairs")
        for item in self.env:
            if (
                not isinstance(item, tuple)
                or len(item) != 2
                or not all(isinstance(part, str) for part in item)
            ):
                raise ValueError("env must be a tuple of (name, value) string pairs")
            if not _ENV_NAME_RE.match(item[0]) or "\x00" in item[1]:
                raise ValueError(f"invalid environment variable {item[0]!r}")

    @property
    def image_digest_pinned(self) -> bool:
        return image_is_digest_pinned(self.image)


@dataclass(frozen=True)
class OciRuntime:
    """A detected container runtime."""

    name: str
    executable: str
    rootless: bool
    version: str = ""


@dataclass
class OciRunResult:
    returncode: int | None
    stdout: str
    stderr: str
    argv: tuple[str, ...]
    container_name: str
    timed_out: bool = False
    cleanup: dict = field(default_factory=dict)
    boundary: dict = field(default_factory=dict)


RunProcess = Callable[..., subprocess.CompletedProcess]
Which = Callable[[str], "str | None"]


def _probe_rootless(name: str, executable: str, run_process: RunProcess) -> bool:
    if name == "podman":
        probe = [executable, "info", "--format", "{{.Host.Security.Rootless}}"]
    else:
        probe = [executable, "info", "--format", "{{json .SecurityOptions}}"]
    completed = run_process(
        probe,
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_SEC,
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        raise OciRuntimeUnavailableError(
            f"{name} info failed with exit code {completed.returncode}"
        )
    out = (completed.stdout or "").strip()
    if name == "podman":
        return out.lower() == "true"
    return "name=rootless" in out


def _probe_version(executable: str, run_process: RunProcess) -> str:
    completed = run_process(
        [executable, "--version"],
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_SEC,
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        raise OciRuntimeUnavailableError(
            f"{executable} --version failed with exit code {completed.returncode}"
        )
    lines = (completed.stdout or "").strip().splitlines()
    return lines[0] if lines else ""


def detect_oci_runtime(
    preferred: str | None = None,
    *,
    require_rootless: bool = True,
    which: Which = shutil.which,
    run_process: RunProcess = subprocess.run,
) -> OciRuntime:
    """Find a usable runtime, preferring Podman, or raise.

    ``which`` and ``run_process`` are injectable so tests can mock an absent
    or present runtime without a container engine on the machine.
    """
    candidates = (preferred,) if preferred is not None else SUPPORTED_OCI_RUNTIMES
    reasons: list[str] = []
    for name in candidates:
        if name not in SUPPORTED_OCI_RUNTIMES:
            raise ValueError(f"unsupported OCI runtime {name!r}")
        executable = which(name)
        if not executable:
            reasons.append(f"{name}: not found on PATH")
            continue
        # Keep the path ``which`` resolved; only anchor a relative result
        # (from a relative PATH entry) so the launch policy sees an absolute path.
        if not os.path.isabs(executable):
            executable = os.path.abspath(executable)
        try:
            version = _probe_version(executable, run_process)
            rootless = _probe_rootless(name, executable, run_process)
        except (OSError, subprocess.SubprocessError, OciRuntimeUnavailableError) as exc:
            reasons.append(f"{name}: probe failed ({type(exc).__name__}: {exc})")
            continue
        if require_rootless and not rootless:
            reasons.append(f"{name}: runtime is not rootless")
            continue
        return OciRuntime(name=name, executable=executable, rootless=rootless, version=version)
    raise OciRuntimeUnavailableError(
        "no usable OCI runtime; refusing to run candidate code without a container "
        "(" + "; ".join(reasons) + ")"
    )


def required_isolation_options(
    config: OciSandboxConfig, *, seccomp_profile_path: str | None = None
) -> tuple[str, ...]:
    """Return required options using the path yielded by PrivateSeccompProfile."""
    if config.seccomp_profile is None:
        if seccomp_profile_path is not None:
            raise OciSandboxError("unexpected seccomp profile path when seccomp is disabled")
    elif not isinstance(seccomp_profile_path, str) or not os.path.isabs(seccomp_profile_path):
        raise OciSandboxError("configured seccomp requires an absolute prepared profile path")
    tmpfs_opts = ["rw", "nosuid", "nodev", f"size={config.tmpfs_size_mb}m"]
    if config.tmpfs_noexec:
        tmpfs_opts.insert(1, "noexec")
    return (
        "--rm",
        "--network=none",
        "--read-only",
        f"--tmpfs={config.tmpfs_path}:{','.join(tmpfs_opts)}",
        f"--memory={config.memory_limit_mb}m",
        f"--memory-swap={config.memory_limit_mb}m",
        f"--cpus={_format_cpus(config.cpu_quota)}",
        f"--pids-limit={config.pids_limit}",
        f"--ulimit=core={config.ulimit_core}:{config.ulimit_core}",
        *(
            (f"--ulimit=nofile={config.ulimit_nofile}:{config.ulimit_nofile}",)
            if config.ulimit_nofile is not None else ()
        ),
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        *(
            (f"--security-opt=seccomp={seccomp_profile_path}",)
            if seccomp_profile_path is not None
            else ()
        ),
        f"--user={config.user}",
        "--pull=never",
    )


def _format_cpus(value: float) -> str:
    text = f"{float(value):.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _host_mount_source(workspace_dir: Path) -> str:
    source = str(Path(workspace_dir).resolve())
    if "," in source or "\x00" in source or "\n" in source:
        raise OciSandboxError(
            "workspace path must not contain ',' or control characters for --mount"
        )
    return source


def build_oci_run_command(
    config: OciSandboxConfig,
    runtime: OciRuntime,
    *,
    workspace_dir: Path,
    command: Sequence[str],
    container_name: str,
    interactive: bool = False,
    seccomp_profile_path: str | None = None,
) -> tuple[str, ...]:
    """Build the full ``<runtime> run`` argv for one candidate command."""
    if isinstance(command, (str, bytes)) or not command:
        raise ValueError("command must be a non-empty sequence of arguments")
    if not all(isinstance(arg, str) for arg in command):
        raise ValueError("command arguments must be strings")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", container_name):
        raise ValueError(f"invalid container name {container_name!r}")
    mount = (
        f"--mount=type=bind,src={_host_mount_source(workspace_dir)},"
        f"dst={CONTAINER_WORKSPACE_PATH}"
    )
    if not config.workspace_writable:
        mount += ",readonly"
    argv: list[str] = [
        runtime.executable,
        "run",
        *required_isolation_options(config, seccomp_profile_path=seccomp_profile_path),
    ]
    argv.append(f"--name={container_name}")
    argv.append(f"--workdir={CONTAINER_WORKSPACE_PATH}")
    argv.append(mount)
    for name, value in config.env:
        argv.append(f"--env={name}={value}")
    if interactive:
        argv.append("--interactive")
    argv.append(config.image)
    argv.extend(command)
    return tuple(argv)


def oci_boundary_metadata(config: OciSandboxConfig, runtime: OciRuntime | None) -> dict:
    """Describe what the runner requests; enforcement is the runtime's."""
    return {
        "schema": OCI_SANDBOX_SCHEMA,
        "execution": "oci_container",
        "runtime": None if runtime is None else runtime.name,
        "runtime_version": None if runtime is None else runtime.version,
        "rootless": None if runtime is None else runtime.rootless,
        "require_rootless": config.require_rootless,
        "image": config.image,
        "image_digest_pinned": config.image_digest_pinned,
        "strict_image_digest": config.strict_image_digest,
        "image_pull": "never",
        "network": "none",
        "root_filesystem": "read_only",
        "scratch": {
            "path": config.tmpfs_path,
            "type": "tmpfs",
            "size_mb": config.tmpfs_size_mb,
            "noexec": config.tmpfs_noexec,
        },
        "workspace_mount": {
            "path": CONTAINER_WORKSPACE_PATH,
            "writable": config.workspace_writable,
        },
        "resource_limits": {
            "memory_mb": config.memory_limit_mb,
            "swap": "none_beyond_memory_limit",
            "cpus": float(config.cpu_quota),
            "pids": config.pids_limit,
        },
        "capabilities": "all_dropped",
        "no_new_privileges": True,
        "user": config.user,
        "seccomp_profile": {
            "enabled": config.seccomp_profile is not None,
            "sha256": config.seccomp_profile_sha256,
        },
        "argv_policy": "checked_before_launch",
        "enforcement": "container_runtime_and_kernel_not_verified_by_libreevolve",
        "security_sandbox": "oci_isolation_requested_not_audited",
    }


class OciCandidateRunner:
    """Run candidate commands inside a digest-pinned rootless container.

    The runtime is detected lazily on first use (or passed in). Detection
    failure raises :class:`OciRuntimeUnavailableError`; there is no host
    fallback.
    """

    def __init__(
        self,
        config: OciSandboxConfig,
        runtime: OciRuntime | None = None,
        *,
        which: Which = shutil.which,
        run_process: RunProcess = subprocess.run,
    ) -> None:
        if not isinstance(config, OciSandboxConfig):
            raise TypeError("config must be an OciSandboxConfig")
        if runtime is not None:
            if runtime.name not in SUPPORTED_OCI_RUNTIMES:
                raise ValueError(f"unsupported OCI runtime {runtime.name!r}")
            if config.require_rootless and not runtime.rootless:
                raise OciRuntimeUnavailableError("runtime is not rootless")
        self._config = config
        self._runtime = runtime
        self._which = which
        self._run_process = run_process

    @property
    def config(self) -> OciSandboxConfig:
        return self._config

    def runtime(self) -> OciRuntime:
        if self._runtime is None:
            self._runtime = detect_oci_runtime(
                self._config.runtime,
                require_rootless=self._config.require_rootless,
                which=self._which,
                run_process=self._run_process,
            )
        return self._runtime

    def run(
        self,
        workspace_dir: Path,
        command: Sequence[str],
        *,
        timeout_sec: float,
        stdin_text: str | None = None,
    ) -> OciRunResult:
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, (int, float))
            or not (0 < float(timeout_sec) < float("inf"))
        ):
            raise ValueError("timeout_sec must be a positive finite number")
        workspace_dir = Path(workspace_dir)
        if not workspace_dir.is_dir():
            raise OciSandboxError(f"workspace directory does not exist: {workspace_dir}")
        runtime = self.runtime()
        container_name = f"libreevolve-{uuid4().hex}"
        with PrivateSeccompProfile(self._config) as profile_path:
            argv = build_oci_run_command(
                self._config,
                runtime,
                workspace_dir=workspace_dir,
                command=command,
                container_name=container_name,
                interactive=stdin_text is not None,
                seccomp_profile_path=profile_path,
            )
            return self._run_argv(
                argv, runtime, container_name, stdin_text, timeout_sec, profile_path
            )

    def _run_argv(
        self,
        argv: tuple[str, ...],
        runtime: OciRuntime,
        container_name: str,
        stdin_text: str | None, timeout_sec: float, profile_path: str | None,
    ) -> OciRunResult:
        OciCommandPolicy(frozenset(SUPPORTED_OCI_RUNTIMES)).validate(argv)
        enforce_oci_run_policy(
            argv,
            image=self._config.image,
            required_options=required_isolation_options(
                self._config, seccomp_profile_path=profile_path
            ),
            allowed_mounts={CONTAINER_WORKSPACE_PATH: not self._config.workspace_writable},
        )
        boundary = oci_boundary_metadata(self._config, runtime)
        try:
            completed = self._run_process(
                list(argv),
                input=stdin_text,
                stdin=None if stdin_text is not None else subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=float(timeout_sec),
            )
        except subprocess.TimeoutExpired as exc:
            cleanup = self._force_remove(runtime, container_name)
            return OciRunResult(
                returncode=None,
                stdout=_timeout_text(exc.stdout),
                stderr=_timeout_text(exc.stderr),
                argv=argv,
                container_name=container_name,
                timed_out=True,
                cleanup=cleanup,
                boundary=boundary,
            )
        return OciRunResult(
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            argv=argv,
            container_name=container_name,
            boundary=boundary,
        )

    def _force_remove(self, runtime: OciRuntime, container_name: str) -> dict:
        # Killing the CLI client does not stop a daemon-managed container, so
        # remove it by name explicitly.
        cleanup_argv = [runtime.executable, "rm", "--force", container_name]
        try:
            completed = self._run_process(
                cleanup_argv,
                capture_output=True,
                text=True,
                timeout=_CLEANUP_TIMEOUT_SEC,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "action": "rm_force",
                "argv": cleanup_argv,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        return {
            "action": "rm_force",
            "argv": cleanup_argv,
            "ok": completed.returncode == 0,
            "returncode": completed.returncode,
        }


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


class PrivateSeccompProfile:
    """Validate a local profile and expose a private, temporary byte copy."""

    def __init__(self, config: OciSandboxConfig) -> None:
        self.config = config
        self.directory: tempfile.TemporaryDirectory[str] | None = None

    def __enter__(self) -> str | None:
        if self.config.seccomp_profile is None:
            return None
        # A FIFO must reach fstat without waiting for a writer.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(self.config.seccomp_profile, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SECCOMP_PROFILE_BYTES:
                raise OciSandboxError("seccomp profile must be a bounded regular file")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(
                    fd, min(65536, _MAX_SECCOMP_PROFILE_BYTES + 1 - total)
                )
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_SECCOMP_PROFILE_BYTES:
                    raise OciSandboxError("seccomp profile exceeds the 1 MiB limit")
            data = b"".join(chunks)
        finally:
            os.close(fd)
        if hashlib.sha256(data).hexdigest() != self.config.seccomp_profile_sha256:
            raise OciSandboxError("seccomp profile SHA-256 does not match its pin")
        try:
            parsed = json.loads(data, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError) as exc:
            raise OciSandboxError("seccomp profile must contain valid JSON") from exc
        if not isinstance(parsed, dict):
            raise OciSandboxError("seccomp profile JSON must be an object")
        self.directory = tempfile.TemporaryDirectory(prefix="libreevolve-seccomp-")
        try:
            path = Path(self.directory.name) / "profile.json"
            path.write_bytes(data)
            os.chmod(path, 0o600)
            return str(path)
        except BaseException:
            self.directory.cleanup()
            self.directory = None
            raise

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.directory is not None:
            self.directory.cleanup()


def _timeout_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


__all__ = [
    "CONTAINER_WORKSPACE_PATH",
    "OCI_SANDBOX_SCHEMA",
    "OciCandidateRunner",
    "OciImageReferenceError",
    "OciRunResult",
    "OciRuntime",
    "OciRuntimeUnavailableError",
    "OciSandboxConfig",
    "OciSandboxError",
    "PrivateSeccompProfile",
    "SUPPORTED_OCI_RUNTIMES",
    "build_oci_run_command",
    "detect_oci_runtime",
    "image_is_digest_pinned",
    "oci_boundary_metadata",
    "required_isolation_options",
    "validate_image_reference",
]
