"""Candidate validity, archive retention and sampling eligibility (#325).

Three independent notions are kept per evaluated candidate:

* **validity** is the evaluator verdict: ``evaluation["is_valid"] is True``
  and a finite real fitness. It never depends on the archive.
* **archive retention** says whether the program is kept in the search
  archive (any island MAP-Elites cell, cell front, elite, Pareto frontier or
  metric-cell archive) or, under ``invalid_program_retention="diagnostic"``,
  in the database's diagnostic store for lineage and diagnostics. Every
  logged program stays in ``history.jsonl`` whatever its retention.
* **sampling eligibility** says whether the program may be chosen as a
  parent or an inspiration.

Each notion carries a reason from a closed vocabulary. An invalid program is
never sampling-eligible: no policy value allows it. The default policy
(``history_only`` retention, ``archive_retained`` eligibility scope)
reproduces the behaviour before this separation exactly: every program the
island archive retains is samplable and nothing else is.

The ledger records the decision made at admission time. Eligibility at a
later draw is recomputed from the live archive by
:func:`sampling_exclusions`, because a cell occupant can be displaced later.
None of this changes the frozen ``libreevolve.archive_event.v1`` admission
row; the ledger is a separate, optional snapshot.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, get_args

CANDIDATE_STATUS_SCHEMA = "libreevolve.candidate_status.v1"
CANDIDATE_STATUS_LEDGER_SCHEMA = "libreevolve.candidate_status_ledger.v1"
CANDIDATE_STATUS_POLICY_SCHEMA = "libreevolve.candidate_status_policy.v1"
CANDIDATE_STATUS_RUNTIME_SCHEMA = "libreevolve.candidate_status_runtime.v1"

InvalidProgramRetention = Literal["history_only", "diagnostic"]
SamplingEligibilityScope = Literal["archive_retained", "cell_occupants"]

ValidityReason = Literal[
    "valid",
    "invalid_evaluation",
    "non_finite_fitness",
    "invalid_fitness_type",
]
RetentionReason = Literal[
    "archive_cell",
    "archive_elite",
    "archive_pareto_frontier",
    "archive_metric_cell",
    "diagnostic_invalid",
    "history_only_invalid",
    "below_threshold",
    "archive_rejected",
]
EligibilityReason = Literal[
    "archive_retained",
    "cell_occupant",
    "secondary_archive_only",
    "not_retained",
    "invalid",
]

INVALID_PROGRAM_RETENTION_VALUES: tuple[str, ...] = get_args(InvalidProgramRetention)
SAMPLING_ELIGIBILITY_SCOPES: tuple[str, ...] = get_args(SamplingEligibilityScope)
VALIDITY_REASONS: tuple[str, ...] = get_args(ValidityReason)
RETENTION_REASONS: tuple[str, ...] = get_args(RetentionReason)
ELIGIBILITY_REASONS: tuple[str, ...] = get_args(EligibilityReason)

_INVALID_ADMISSION_REASONS = frozenset(
    {"invalid_evaluation", "non_finite_fitness", "invalid_fitness_type"}
)


class CandidateStatusError(ValueError):
    """A candidate status record, ledger or policy is malformed."""


@dataclass(frozen=True)
class CandidateStatusPolicy:
    """Declared retention and eligibility policy (see module docstring)."""

    invalid_program_retention: InvalidProgramRetention = "history_only"
    sampling_eligibility_scope: SamplingEligibilityScope = "archive_retained"

    def __post_init__(self) -> None:
        if self.invalid_program_retention not in INVALID_PROGRAM_RETENTION_VALUES:
            raise CandidateStatusError(
                "invalid_program_retention must be one of "
                f"{list(INVALID_PROGRAM_RETENTION_VALUES)}, "
                f"got {self.invalid_program_retention!r}"
            )
        if self.sampling_eligibility_scope not in SAMPLING_ELIGIBILITY_SCOPES:
            raise CandidateStatusError(
                "sampling_eligibility_scope must be one of "
                f"{list(SAMPLING_ELIGIBILITY_SCOPES)}, "
                f"got {self.sampling_eligibility_scope!r}"
            )

    @property
    def is_default(self) -> bool:
        return self == CandidateStatusPolicy()

    def to_record(self) -> dict:
        return {
            "schema": CANDIDATE_STATUS_POLICY_SCHEMA,
            "invalid_program_retention": self.invalid_program_retention,
            "sampling_eligibility_scope": self.sampling_eligibility_scope,
            # Fixed invariant, recorded so readers need not assume it.
            "invalid_programs_sampling_eligible": False,
        }

    @classmethod
    def from_record(cls, record: object) -> "CandidateStatusPolicy":
        fields = _closed_mapping(
            record,
            "candidate status policy",
            {
                "schema",
                "invalid_program_retention",
                "sampling_eligibility_scope",
                "invalid_programs_sampling_eligible",
            },
        )
        if fields["schema"] != CANDIDATE_STATUS_POLICY_SCHEMA:
            raise CandidateStatusError(
                f"candidate status policy schema must be {CANDIDATE_STATUS_POLICY_SCHEMA!r}"
            )
        if fields["invalid_programs_sampling_eligible"] is not False:
            raise CandidateStatusError(
                "candidate status policy cannot make invalid programs sampling-eligible"
            )
        return cls(
            invalid_program_retention=fields["invalid_program_retention"],
            sampling_eligibility_scope=fields["sampling_eligibility_scope"],
        )

    @classmethod
    def from_config(cls, config: object) -> "CandidateStatusPolicy":
        return cls(
            invalid_program_retention=getattr(
                config, "invalid_program_retention", "history_only"
            ),
            sampling_eligibility_scope=getattr(
                config, "sampling_eligibility_scope", "archive_retained"
            ),
        )


@dataclass(frozen=True)
class CandidateStatus:
    """Admission-time validity, retention and eligibility of one candidate."""

    program_id: str
    valid: bool
    validity_reason: ValidityReason
    retained: bool
    retention_reason: RetentionReason
    sampling_eligible: bool
    eligibility_reason: EligibilityReason
    admission_reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.program_id, str) or not self.program_id:
            raise CandidateStatusError("candidate status program_id must be a non-empty string")
        for name in ("valid", "retained", "sampling_eligible"):
            if not isinstance(getattr(self, name), bool):
                raise CandidateStatusError(f"candidate status {name} must be boolean")
        _require_member("validity_reason", self.validity_reason, VALIDITY_REASONS)
        _require_member("retention_reason", self.retention_reason, RETENTION_REASONS)
        _require_member("eligibility_reason", self.eligibility_reason, ELIGIBILITY_REASONS)
        if not isinstance(self.admission_reason, str) or not self.admission_reason:
            raise CandidateStatusError(
                "candidate status admission_reason must be a non-empty string"
            )
        if self.valid != (self.validity_reason == "valid"):
            raise CandidateStatusError("candidate status validity and its reason disagree")
        if not self.valid and self.sampling_eligible:
            raise CandidateStatusError("an invalid candidate is never sampling-eligible")
        if not self.valid and self.eligibility_reason != "invalid":
            raise CandidateStatusError(
                "an invalid candidate's eligibility reason must be 'invalid'"
            )
        if self.sampling_eligible and not self.retained:
            raise CandidateStatusError(
                "a candidate that is not retained cannot be sampling-eligible"
            )
        if self.retained != (self.retention_reason in _RETAINED_REASONS):
            raise CandidateStatusError("candidate status retention and its reason disagree")
        if self.sampling_eligible != (self.eligibility_reason in _ELIGIBLE_REASONS):
            raise CandidateStatusError("candidate status eligibility and its reason disagree")

    def to_record(self) -> dict:
        return {
            "schema": CANDIDATE_STATUS_SCHEMA,
            "program_id": self.program_id,
            "validity": {"valid": self.valid, "reason": self.validity_reason},
            "retention": {"retained": self.retained, "reason": self.retention_reason},
            "sampling_eligibility": {
                "eligible": self.sampling_eligible,
                "reason": self.eligibility_reason,
            },
            "admission_reason": self.admission_reason,
        }

    @classmethod
    def from_record(cls, record: object) -> "CandidateStatus":
        fields = _closed_mapping(
            record,
            "candidate status",
            {
                "schema",
                "program_id",
                "validity",
                "retention",
                "sampling_eligibility",
                "admission_reason",
            },
        )
        if fields["schema"] != CANDIDATE_STATUS_SCHEMA:
            raise CandidateStatusError(
                f"candidate status schema must be {CANDIDATE_STATUS_SCHEMA!r}"
            )
        validity = _closed_mapping(fields["validity"], "candidate validity", {"valid", "reason"})
        retention = _closed_mapping(
            fields["retention"], "candidate retention", {"retained", "reason"}
        )
        eligibility = _closed_mapping(
            fields["sampling_eligibility"],
            "candidate sampling eligibility",
            {"eligible", "reason"},
        )
        return cls(
            program_id=fields["program_id"],
            valid=validity["valid"],
            validity_reason=validity["reason"],
            retained=retention["retained"],
            retention_reason=retention["reason"],
            sampling_eligible=eligibility["eligible"],
            eligibility_reason=eligibility["reason"],
            admission_reason=fields["admission_reason"],
        )


_RETAINED_REASONS = frozenset(
    {
        "archive_cell",
        "archive_elite",
        "archive_pareto_frontier",
        "archive_metric_cell",
        "diagnostic_invalid",
    }
)
_ELIGIBLE_REASONS = frozenset({"archive_retained", "cell_occupant"})


def classify_admission(
    event: Mapping[str, object], policy: CandidateStatusPolicy
) -> CandidateStatus:
    """Derive a candidate's three statuses from its admission event.

    ``event`` is the dictionary :meth:`ProgramDatabase.admit` returns. The
    event is read, never changed.
    """
    program_id = event.get("program_id")
    admission_reason = event.get("reason")
    if not isinstance(admission_reason, str) or not admission_reason:
        raise CandidateStatusError("admission event reason must be a non-empty string")
    if event.get("evaluation_is_valid") is not True:
        validity_reason: ValidityReason = "invalid_evaluation"
    elif admission_reason in _INVALID_ADMISSION_REASONS:
        validity_reason = admission_reason  # type: ignore[assignment]
    else:
        validity_reason = "valid"
    if validity_reason != "valid":
        diagnostic = policy.invalid_program_retention == "diagnostic"
        return CandidateStatus(
            program_id=program_id,  # type: ignore[arg-type]
            valid=False,
            validity_reason=validity_reason,
            retained=diagnostic,
            retention_reason="diagnostic_invalid" if diagnostic else "history_only_invalid",
            sampling_eligible=False,
            eligibility_reason="invalid",
            admission_reason=admission_reason,
        )
    entered_cell = event.get("entered_cell") is True
    if event.get("search_state_changed") is not True:
        retention_reason: RetentionReason = (
            "below_threshold" if admission_reason == "below_threshold" else "archive_rejected"
        )
        return CandidateStatus(
            program_id=program_id,  # type: ignore[arg-type]
            valid=True,
            validity_reason="valid",
            retained=False,
            retention_reason=retention_reason,
            sampling_eligible=False,
            eligibility_reason="not_retained",
            admission_reason=admission_reason,
        )
    if entered_cell:
        retention_reason = "archive_cell"
    elif event.get("elite_retained") is True:
        retention_reason = "archive_elite"
    elif event.get("pareto_frontier_retained") is True or event.get(
        "pareto_frontier_replaced_ids"
    ):
        retention_reason = "archive_pareto_frontier"
    else:
        retention_reason = "archive_metric_cell"
    if policy.sampling_eligibility_scope == "archive_retained":
        eligible, eligibility_reason = True, "archive_retained"
    elif entered_cell:
        eligible, eligibility_reason = True, "cell_occupant"
    else:
        eligible, eligibility_reason = False, "secondary_archive_only"
    return CandidateStatus(
        program_id=program_id,  # type: ignore[arg-type]
        valid=True,
        validity_reason="valid",
        retained=True,
        retention_reason=retention_reason,
        sampling_eligible=eligible,
        eligibility_reason=eligibility_reason,  # type: ignore[arg-type]
        admission_reason=admission_reason,
    )


def sampling_exclusions(
    retained_ids: Iterable[str],
    cell_occupant_ids: Iterable[str],
    policy: CandidateStatusPolicy,
) -> frozenset[str]:
    """Ids the live archive retains that the policy keeps out of sampling.

    Under ``archive_retained`` nothing retained is excluded. Under
    ``cell_occupants`` every retained program that does not currently occupy
    a MAP-Elites cell is excluded. Invalid programs are never in the island
    archive, so they never reach a sampling pool.
    """
    if policy.sampling_eligibility_scope == "archive_retained":
        return frozenset()
    return frozenset(retained_ids) - frozenset(cell_occupant_ids)


class CandidateStatusLedger:
    """Admission-time statuses in admission order, keyed by program id."""

    def __init__(self, policy: CandidateStatusPolicy) -> None:
        self._policy = policy
        self._statuses: dict[str, CandidateStatus] = {}

    @property
    def policy(self) -> CandidateStatusPolicy:
        return self._policy

    def record(self, status: CandidateStatus) -> None:
        """Record a status; a re-admitted id keeps its slot, newest status wins.

        ``ProgramDatabase.admit`` accepts a repeated id for candidates that
        never reach the archive, so the ledger follows the latest verdict.
        """
        if not isinstance(status, CandidateStatus):
            raise CandidateStatusError("candidate status ledger records CandidateStatus values")
        self._statuses[status.program_id] = status

    def get(self, program_id: str) -> CandidateStatus | None:
        return self._statuses.get(program_id)

    def statuses(self) -> list[CandidateStatus]:
        return list(self._statuses.values())

    def ids_where(self, *, retention_reason: str) -> list[str]:
        return [
            status.program_id
            for status in self._statuses.values()
            if status.retention_reason == retention_reason
        ]

    def counts(self) -> dict:
        counts: dict[str, dict[str, int]] = {
            "validity": {},
            "retention": {},
            "sampling_eligibility": {},
        }
        for status in self._statuses.values():
            for group, reason in (
                ("validity", status.validity_reason),
                ("retention", status.retention_reason),
                ("sampling_eligibility", status.eligibility_reason),
            ):
                counts[group][reason] = counts[group].get(reason, 0) + 1
        return counts

    def snapshot(self) -> dict:
        return {
            "schema": CANDIDATE_STATUS_LEDGER_SCHEMA,
            "policy": self._policy.to_record(),
            "statuses": [status.to_record() for status in self._statuses.values()],
        }

    @classmethod
    def restore(
        cls, snapshot: object, policy: CandidateStatusPolicy
    ) -> "CandidateStatusLedger":
        """Rebuild a ledger, refusing one written under a different policy."""
        fields = _closed_mapping(
            snapshot, "candidate status ledger", {"schema", "policy", "statuses"}
        )
        if fields["schema"] != CANDIDATE_STATUS_LEDGER_SCHEMA:
            raise CandidateStatusError(
                f"candidate status ledger schema must be {CANDIDATE_STATUS_LEDGER_SCHEMA!r}"
            )
        recorded = CandidateStatusPolicy.from_record(fields["policy"])
        if recorded != policy:
            raise CandidateStatusError(
                "candidate status ledger was written under policy "
                f"{recorded.to_record()!r}, not the configured {policy.to_record()!r}"
            )
        statuses = fields["statuses"]
        if not isinstance(statuses, list):
            raise CandidateStatusError("candidate status ledger statuses must be a list")
        ledger = cls(policy)
        for record in statuses:
            status = CandidateStatus.from_record(record)
            if ledger.get(status.program_id) is not None:
                raise CandidateStatusError(
                    f"candidate status ledger repeats program id {status.program_id!r}"
                )
            ledger.record(status)
        return ledger


def compare_replayed_ledger(
    source: CandidateStatusLedger, replayed: CandidateStatusLedger
) -> dict:
    """Check a resume's replayed ledger against the source run's ledger.

    Every program both ledgers hold must have the same statuses. Programs
    only the source holds were admitted after the checkpoint
    (``not_replayed``). Programs only the replay holds were admitted after
    the source manifest was written (``unverified``). Raises
    :class:`CandidateStatusError` on a policy or status disagreement.
    """
    if source.policy != replayed.policy:
        raise CandidateStatusError(
            "replayed candidate status policy differs from the source run's policy"
        )
    verified = unverified = 0
    for status in replayed.statuses():
        recorded = source.get(status.program_id)
        if recorded is None:
            unverified += 1
            continue
        if recorded != status:
            raise CandidateStatusError(
                f"replayed candidate status for {status.program_id!r} differs from "
                f"the source run: {recorded.to_record()!r} != {status.to_record()!r}"
            )
        verified += 1
    not_replayed = sum(
        1 for status in source.statuses() if replayed.get(status.program_id) is None
    )
    return {
        "verified": verified,
        "not_replayed": not_replayed,
        "unverified": unverified,
        "mismatched": 0,
    }


def _closed_mapping(value: object, label: str, keys: set[str]) -> dict:
    if not isinstance(value, Mapping):
        raise CandidateStatusError(f"{label} must be a mapping")
    actual = set(value)
    if actual != keys:
        missing = sorted(keys - actual)
        unexpected = sorted(str(key) for key in actual - keys)
        raise CandidateStatusError(
            f"{label} fields mismatch: missing={missing}, unexpected={unexpected}"
        )
    return dict(value)


def _require_member(name: str, value: object, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise CandidateStatusError(
            f"candidate status {name} must be one of {list(allowed)}, got {value!r}"
        )
