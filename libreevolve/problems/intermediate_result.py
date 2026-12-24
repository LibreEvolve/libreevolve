"""Fictional, inert intermediate-result declarations and validation.

Digests and lineage are caller assertions. This module neither reads artifact
content nor establishes that a search, evaluation, or evolution occurred.
"""
from dataclasses import dataclass

from .abstractions import ArtifactIdentity


@dataclass(frozen=True)
class ElementDeclaration:
    identity: ArtifactIdentity
    budget: int
    parent: ArtifactIdentity | None

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ArtifactIdentity):
            raise ValueError("identity must be an ArtifactIdentity")
        if type(self.budget) is not int or self.budget < 0:
            raise ValueError("budget must be a nonnegative integer")
        if self.parent is not None and not isinstance(self.parent, ArtifactIdentity):
            raise ValueError("parent must be an ArtifactIdentity or None")
        if self.parent is not None and self.parent.role != self.identity.role:
            raise ValueError("parent role must match element role")


@dataclass(frozen=True)
class IntermediateResult:
    first: ElementDeclaration
    second: ElementDeclaration

    def __post_init__(self) -> None:
        if not isinstance(self.first, ElementDeclaration) or not isinstance(self.second, ElementDeclaration):
            raise ValueError("both elements must be declared")
        if self.first.identity == self.second.identity:
            raise ValueError("element identities must differ")


def validate_result(result: IntermediateResult, expected: IntermediateResult) -> None:
    """Reject any difference from an independently supplied trusted declaration.

    This compares metadata only. It cannot authenticate either declaration or
    verify that a digest matches bytes. The caller supplies trusted expectations.
    """
    if not isinstance(result, IntermediateResult) or not isinstance(expected, IntermediateResult):
        raise ValueError("result and expectation must be IntermediateResult values")
    if result != expected:
        raise ValueError("intermediate result does not match expectation")
