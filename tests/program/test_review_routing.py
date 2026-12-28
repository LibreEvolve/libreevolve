"""Check the fictional routing records, not real identities or approvals."""
import copy
import json
from pathlib import Path
import re

import pytest


DOC = Path("docs/review-routing-alphaevolve.md")


def records():
    blocks = re.findall(r"```json\n(.*?)\n```", DOC.read_text(encoding="utf-8"), re.S)
    return [json.loads(block) for block in blocks]


def complete(record):
    """Exercise the documented minimum structural gate on fixture declarations."""
    if not re.fullmatch(r"[0-9a-f]{40}", record["revision"]):
        return False
    evidence = record["evidence"]
    if not evidence or any(
        not item["ref"] or not re.fullmatch(r"sha256:[0-9a-f]{64}", item["digest"])
        for item in evidence
    ):
        return False
    refs = {item["ref"]: item["digest"] for item in evidence}
    if len(refs) != len(evidence):
        return False
    decisions = record["decisions"]
    if set(decisions) != {"scientific", "engineering"}:
        return False
    people = [record["author"]] + [d["reviewer"] for d in decisions.values()]
    if any(not person for person in people) or len(set(people)) != 3:
        return False
    return all(
        d["status"] == "approved"
        and d["revision"] == record["revision"]
        and d["evidence"] == refs
        for d in decisions.values()
    )


def test_fictional_examples():
    complete_record, blocked_record = records()
    assert complete_record["state"] == "complete"
    assert complete(complete_record)
    assert blocked_record["state"] == "blocked"
    assert not complete(blocked_record)
    assert blocked_record["decisions"]["scientific"]["revision"] != blocked_record["revision"]


@pytest.mark.parametrize("change", ["self_review", "same_reviewer", "stale", "missing_evidence", "changed_digest", "disagreement", "missing_decision"])
def test_invalidated_or_incomplete_review_is_blocked(change):
    record = copy.deepcopy(records()[0])
    scientific = record["decisions"]["scientific"]
    engineering = record["decisions"]["engineering"]
    if change == "self_review":
        scientific["reviewer"] = record["author"]
    elif change == "same_reviewer":
        engineering["reviewer"] = scientific["reviewer"]
    elif change == "stale":
        record["revision"] = "f" * 40
    elif change == "missing_evidence":
        del scientific["evidence"][next(iter(scientific["evidence"]))]
    elif change == "changed_digest":
        record["evidence"][0]["digest"] = "sha256:" + "f" * 64
    elif change == "disagreement":
        engineering["status"] = "changes_requested"
    else:
        del record["decisions"]["engineering"]
    assert not complete(record)
