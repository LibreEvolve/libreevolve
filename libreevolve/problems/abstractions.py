"""In-memory fictional artifact identity and constructor role labels.

These values describe data only; they do not represent executable programs or
provide search, mutation, or evaluator behavior.
"""
from dataclasses import dataclass
from enum import Enum
import re


class ConstructorRole(str, Enum):
    RAW = "raw"
    CONSTRUCTOR = "constructor"
    SEARCH = "search"
    COEVOLUTION = "coevolution"


@dataclass(frozen=True)
class ArtifactIdentity:
    """Identity of a fictional artifact, with a lowercase SHA-256 digest."""

    name: str
    sha256: str
    role: ConstructorRole

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.name):
            raise ValueError("invalid artifact name")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("invalid SHA-256 digest")
        if not isinstance(self.role, ConstructorRole):
            raise ValueError("invalid constructor role")
