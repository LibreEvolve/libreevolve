"""Validate fictional, precomputed stage receipts; never run an evaluator.

This standalone contract does not validate runtime eligibility, costs, identities,
or reproduce any evaluation system. A receipt describes an ordered prefix of a
caller-supplied stage plan and ends in success or a terminal failure.
"""
from dataclasses import dataclass

from .fictional_outcomes import Outcome


@dataclass(frozen=True)
class StageReceipt:
    stage: str
    outcome: Outcome


def validate_stage_receipts(plan: list[str], receipts: list[StageReceipt]) -> None:
    """Require a nonempty ordered progression ending in success or failure.

    VALID advances; any other Outcome terminates. A successful receipt must
    cover the whole plan. Malformed, missing, repeated, and post-failure stages
    are rejected rather than interpreted as evidence of a run.
    """
    if type(plan) is not list or not plan:
        raise ValueError("plan must be a nonempty list")
    if any(type(s) is not str or not s or s.strip() != s for s in plan):
        raise ValueError("stage names must be nonempty canonical strings")
    if len(set(plan)) != len(plan):
        raise ValueError("stage names must be unique")
    if type(receipts) is not list or not receipts or len(receipts) > len(plan):
        raise ValueError("receipts must be a nonempty plan prefix")
    for i, receipt in enumerate(receipts):
        if (type(receipt) is not StageReceipt or type(receipt.stage) is not str
                or type(receipt.outcome) is not Outcome):
            raise ValueError("invalid receipt")
        if receipt.stage != plan[i]:
            raise ValueError("receipts must follow the plan")
        if receipt.outcome is not Outcome.VALID and i != len(receipts) - 1:
            raise ValueError("terminal failure must be last")
    if receipts[-1].outcome is Outcome.VALID and len(receipts) != len(plan):
        raise ValueError("success must cover the plan")
