"""Artifact identity and constructor role labels for search elements.

An :class:`ArtifactIdentity` names one artifact (for example a candidate
workspace) by a lowercase SHA-256 digest. Identities can be built from bytes,
from a :class:`~libreevolve.core.candidate.CandidateWorkspace`, from a
:class:`~libreevolve.population.program.Program` or from a loaded
:class:`~libreevolve.problems.loader.Problem` seed, and checked against those
sources again. A matching digest says that content is unchanged; it does not
say the content is correct, safe or was produced by any particular search.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import re
from typing import TYPE_CHECKING

from libreevolve.core.candidate import CandidateWorkspace

if TYPE_CHECKING:  # pragma: no cover - import only for type checkers
    from libreevolve.population.program import Program
    from libreevolve.problems.loader import Problem

_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class ConstructorRole(str, Enum):
    RAW = "raw"
    CONSTRUCTOR = "constructor"
    SEARCH = "search"
    COEVOLUTION = "coevolution"


def bytes_sha256(data: bytes | bytearray) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("artifact content must be bytes")
    return hashlib.sha256(bytes(data)).hexdigest()


def workspace_sha256(workspace: CandidateWorkspace) -> str:
    """Return the canonical SHA-256 of a candidate workspace.

    The encoding matches the digest the optimization loop records as
    ``workspace_sha256``: primary file, files sorted by path and static-file
    records, as compact sorted-key JSON.
    """
    if not isinstance(workspace, CandidateWorkspace):
        raise ValueError("workspace must be a CandidateWorkspace")
    payload = {
        "primary_file": workspace.primary_file,
        "files": [[path, workspace.files[path]] for path in sorted(workspace.files)],
        "static_files": [dict(item) for item in workspace.static_files],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def problem_seed_workspace(problem: Problem, index: int) -> CandidateWorkspace:
    """Return seed ``index`` of a loaded problem as a candidate workspace."""
    if type(index) is not int or index < 0:
        raise ValueError("seed index must be a nonnegative integer")
    if problem.initial_workspaces:
        seeds = list(problem.initial_workspaces)
        if index >= len(seeds):
            raise ValueError(f"problem has no seed workspace {index}")
        return seeds[index]
    if index >= len(problem.initial_programs):
        raise ValueError(f"problem has no seed program {index}")
    return CandidateWorkspace({"main.py": problem.initial_programs[index]}, "main.py")


@dataclass(frozen=True)
class ArtifactIdentity:
    """Identity of an artifact, with a lowercase SHA-256 digest."""

    name: str
    sha256: str
    role: ConstructorRole

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME_RE.fullmatch(self.name):
            raise ValueError("invalid artifact name")
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise ValueError("invalid SHA-256 digest")
        if not isinstance(self.role, ConstructorRole):
            raise ValueError("invalid constructor role")

    # -- construction from content -------------------------------------
    @classmethod
    def from_bytes(cls, name: str, data: bytes | bytearray, role: ConstructorRole) -> ArtifactIdentity:
        return cls(name, bytes_sha256(data), role)

    @classmethod
    def from_workspace(
        cls, name: str, workspace: CandidateWorkspace, role: ConstructorRole
    ) -> ArtifactIdentity:
        return cls(name, workspace_sha256(workspace), role)

    @classmethod
    def from_program(
        cls, program: Program, role: ConstructorRole, name: str | None = None
    ) -> ArtifactIdentity:
        """Identify a program's workspace; the default name is ``p-<program.id>``."""
        from libreevolve.population.program import Program

        if not isinstance(program, Program):
            raise ValueError("program must be a Program")
        if name is None:
            name = f"p-{program.id}"
        return cls.from_workspace(name, program.workspace(), role)

    @classmethod
    def from_problem_seed(
        cls, problem: Problem, index: int, role: ConstructorRole, name: str
    ) -> ArtifactIdentity:
        return cls.from_workspace(name, problem_seed_workspace(problem, index), role)

    # -- verification ----------------------------------------------------
    def verify_bytes(self, data: bytes | bytearray) -> None:
        if bytes_sha256(data) != self.sha256:
            raise ValueError(f"artifact {self.name!r} digest does not match content")

    def verify_workspace(self, workspace: CandidateWorkspace) -> None:
        if workspace_sha256(workspace) != self.sha256:
            raise ValueError(f"artifact {self.name!r} digest does not match workspace")

    def verify_program(self, program: Program) -> None:
        from libreevolve.population.program import Program

        if not isinstance(program, Program):
            raise ValueError("program must be a Program")
        self.verify_workspace(program.workspace())

    # -- records ---------------------------------------------------------
    def to_record(self) -> dict[str, str]:
        return {"name": self.name, "sha256": self.sha256, "role": self.role.value}

    @classmethod
    def from_record(cls, record: object) -> ArtifactIdentity:
        if not isinstance(record, dict) or set(record) != {"name", "sha256", "role"}:
            raise ValueError("artifact identity record must have exactly name, sha256 and role")
        try:
            role = ConstructorRole(record["role"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid constructor role") from exc
        return cls(record["name"], record["sha256"], role)
